"""Deduplication, in three stages.

Deliberately NOT a content hash. docs/plan.md s7 proposed
`id = hash(company + title + location)`, which makes the identity, the match
rule and the join key for the user's hand-typed columns all the same thing.
Improving normalisation then changes every hash, forks every row, and orphans
every status and note -- with no migration path, because a hash is one-way.

Instead: a surrogate `id`, normalised fields stored as real columns, and
matching as a function over those columns that can be changed freely.

Location is a compatibility CHECK, never part of the key. It is the least
consistently formatted field across sources -- Adzuna gives
['Australia', 'New South Wales', 'Sydney'], Seek gives 'Sydney CBD, Inner West
& Eastern Suburbs', GradConnection often gives nothing. Keying on it produces
three rows for one job, which defeats `all_sources`, the column that exists
specifically to show cross-posting.
"""

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

from src.models import Job
from src.normalise import locations_compatible, title_tokens


@dataclass
class DedupeStats:
    incoming: int = 0
    intra_run_exact: int = 0
    intra_run_fuzzy: int = 0
    exact_matches: int = 0
    fuzzy_matches: int = 0
    new: int = 0

    @property
    def intra_run_collapsed(self) -> int:
        return self.intra_run_exact + self.intra_run_fuzzy


@dataclass
class DedupeResult:
    to_insert: list[Job] = field(default_factory=list)
    to_update: list[Job] = field(default_factory=list)
    stats: DedupeStats = field(default_factory=DedupeStats)


def jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def titles_match(a: Job, b: Job, threshold: float) -> bool:
    return jaccard(title_tokens(a.title_norm), title_tokens(b.title_norm)) >= threshold


#: Sources whose native id is the EMPLOYER's own requisition id, issued by
#: the ATS this pipeline read directly. Two different ids from one of these,
#: at one company, are two openings -- the employer said so by raising two
#: requisitions -- and merging them makes one listing's url and identity
#: vanish into the other's row.
#:
#: Aggregators are deliberately not on this list, because for them a differing
#: id is not evidence of anything. Adzuna lists one Cochlear internship twice
#: under two ids (`test_cross_posted_variant_folds_into_one_row`), and Indeed's
#: activation mail has no usable link at all so its row falls back to a content
#: hash and merges with the daily alert's real `jk` later
#: (`test_indeeds_two_templates_collapse_to_one_row`, docs/design-notes.md "Prosple and
#: Indeed"). Both of those merges are the intended behaviour.
_AUTHORITATIVE_ID_SOURCES = ("watchlist",)


def _requisition_ids(job: Job, prefix: str) -> set[str]:
    return {s for s in job.source_id_set if s.startswith(f"{prefix}:")}


def _distinct_requisitions(a: Job, b: Job) -> bool:
    """Two rows the SAME ATS gave different requisition ids."""
    for prefix in _AUTHORITATIVE_ID_SOURCES:
        ids_a, ids_b = _requisition_ids(a, prefix), _requisition_ids(b, prefix)
        if ids_a and ids_b and not (ids_a & ids_b):
            return True
    return False


def is_same_job(a: Job, b: Job, threshold: float) -> bool:
    """Company blocking + title token-set similarity + location compatibility."""
    if a.source_id_set & b.source_id_set:
        return True
    if _distinct_requisitions(a, b):
        return False
    if not a.company_norm or a.company_norm != b.company_norm:
        return False
    if not titles_match(a, b, threshold):
        return False
    return locations_compatible(a.location_bucket, b.location_bucket)


def absorb(target: Job, other: Job) -> None:
    """Fold `other` into `target`, keeping the earliest identity and URL.

    The one definition of what two records of the same job add up to. Used
    within a run, against the store, and by Store.merge() when two STORED rows
    turn out to be one job.
    """
    target.source_ids = ",".join(sorted(target.source_id_set | other.source_id_set))
    target.all_sources = ",".join(sorted(target.all_source_set | other.all_source_set))
    if other.first_seen and (not target.first_seen or other.first_seen < target.first_seen):
        target.first_seen = other.first_seen
        target.source = other.source
    if other.last_seen and (not target.last_seen or other.last_seen > target.last_seen):
        target.last_seen = other.last_seen
    if not target.url and other.url:
        target.url = other.url
    # Prefer whichever record actually carries a description -- but rank
    # COMPLETENESS above length, because length alone loses the scarcer thing.
    # A watchlist row holds the full ad; an alert email holds a teaser that can
    # easily be longer, and merging on length replaced the full text AND
    # cleared `description_is_complete` with it. That flag is the only thing
    # between the eligibility classifier and inferring `open` from silence, so
    # a lost one silently reverts the row to `unknown` at the next
    # reclassification. WSP is a live candidate: watchlist-listed and
    # Prosple-delivered.
    if (other.description_is_complete, len(other.description)) > (
        target.description_is_complete, len(target.description)
    ):
        target.description = other.description
        target.description_is_complete = other.description_is_complete
    if target.closing_date is None and other.closing_date is not None:
        target.closing_date = other.closing_date

    # A STATED salary always beats an ESTIMATED one, whichever source arrived
    # first. docs/plan.md s5/s8.2: never rank a predicted figure as if the employer
    # had published it. Adzuna predicts; an alert email quotes. Without this,
    # merge order decides which number survives, and Adzuna is fetched first.
    _absorb_salary(target, other)


def _absorb_salary(target: Job, other: Job) -> None:
    """One rule: an ESTIMATED figure never overwrites a STATED one.

    Otherwise the newer value wins, so a same-source refresh still updates a
    changed number.
    """
    if other.salary_min is None and other.salary_max is None:
        return
    target_has = target.salary_min is not None or target.salary_max is not None
    if target_has and other.salary_is_estimated and not target.salary_is_estimated:
        return
    target.salary_min = other.salary_min
    target.salary_max = other.salary_max
    target.salary_is_estimated = other.salary_is_estimated


def collapse_intra_run(jobs: list[Job], threshold: float) -> tuple[list[Job], DedupeStats]:
    """Stage 0. One run fires several queries; the same job comes back on more
    than one of them. Collapse before anything touches the database.
    """
    stats = DedupeStats(incoming=len(jobs))
    by_source_id: dict[str, Job] = {}
    kept: list[Job] = []

    for job in jobs:
        hit = next((by_source_id[s] for s in job.source_id_set if s in by_source_id), None)
        if hit is not None:
            absorb(hit, job)
            stats.intra_run_exact += 1
            continue
        kept.append(job)
        for sid in job.source_id_set:
            by_source_id[sid] = job

    # Then a fuzzy pass over what survived -- matters once Phase 4 adds sources
    # that post the same role under different native ids.
    by_company: dict[str, list[Job]] = {}
    survivors: list[Job] = []
    for job in kept:
        bucket = by_company.setdefault(job.company_norm, [])
        hit = next((c for c in bucket if is_same_job(c, job, threshold)), None)
        if hit is not None and job.company_norm:
            absorb(hit, job)
            stats.intra_run_fuzzy += 1
            continue
        bucket.append(job)
        survivors.append(job)

    return survivors, stats


def _oldest_first(job: Job):
    """Sort key: the row seen first, then its id. Wherever two stored rows
    compete, the older identity wins -- it is the one my marks, and the ids
    printed in emails already sent, are attached to."""
    return (job.first_seen or date.max, job.id)


def _exact_match(job: Job, source_index: dict[str, Job]) -> Job | None:
    """The stored row that shares a native source id with `job`.

    A listing that has already merged across sources carries several ids, and
    they can point at DIFFERENT stored rows: one row holding its Adzuna ids,
    another its LinkedIn and Seek ones. Taking whichever id a set happened to
    yield first made the answer depend on Python's per-process hash seed, so
    two runs over the same data stored different rows (measured 2026-11-13:
    one listing, replayed under different seeds). The oldest row wins, as it
    does in find_duplicate_pairs.
    """
    hits = {id(row): row for sid in job.source_id_set
            if (row := source_index.get(sid)) is not None}
    return min(hits.values(), key=_oldest_first) if hits else None


def find_duplicate_pairs(
    jobs: list[Job], threshold: float
) -> list[tuple[Job, Job]]:
    """Find rows already in the store that match each other.

    Run after a NORM_VERSION migration: better normalisation can reveal that
    two rows written under the old rules were always the same job. Returns
    (keep, drop) pairs with the older row kept, so identity -- and the user's
    hand-typed columns attached to it -- flows to the survivor.
    """
    by_company: dict[str, list[Job]] = {}
    pairs: list[tuple[Job, Job]] = []
    for job in sorted(jobs, key=_oldest_first):
        if not job.company_norm:
            continue
        bucket = by_company.setdefault(job.company_norm, [])
        keep = next((c for c in bucket if is_same_job(c, job, threshold)), None)
        if keep is not None:
            pairs.append((keep, job))
        else:
            bucket.append(job)
    return pairs


DEFAULT_ROUND_GAP_DAYS = 21
DEFAULT_ROUND_GAP_DAYS_DATED = 10
#: The longest break between the bot's own runs that is still its normal
#: cadence (Mon/Wed/Fri/Sat, plus a missed run or two). Any longer and the
#: excess is downtime, which is not the listing's silence. See
#: starts_new_round.
OUTAGE_GRACE_DAYS = 7


def starts_new_round(existing: Job, fresh: Job, gap_days: int,
                     dated_gap_days: int = DEFAULT_ROUND_GAP_DAYS_DATED,
                     previous_run: date | None = None) -> bool:
    """Is `fresh` the same position OPENED AGAIN, rather than the same ad?

    Same employer, same title, so it lands on the stored row -- and what I
    said about that row ("applied") was about the round that was open then.

    The signal is SILENCE: no source reported the listing for a while, and
    then one did. Alert emails repeat a running ad weekly and the watchlist
    sees it every run, so a listing that went quiet and came back was taken
    down and put up again. How long a silence is needed depends on what else
    is known:

      * `dated_gap_days` when the stored deadline has passed and the fresh
        listing states a later one that is still ahead. The dates agree a
        round ended and another began, so less silence is asked for.
      * `gap_days` otherwise.

    A new deadline ALONE is not a round. Measured on the store, 2026-09-29:
    eight listings had a stored deadline that had passed and a fresh one
    ahead, and every one had been advertised without a break -- EY's
    vacationer program rolling 17 Aug to 16 Oct, Cochlear's watchlist rows.
    Those are extensions, and I have already applied.

    While the stored deadline is still ahead it is the same round whatever
    else is true, and a fresh listing repeating a deadline that has passed is
    a stale alert. 0 for either gap switches that signal off.

    Silence only counts while the bot was looking. `previous_run` is the
    newest ingest before this sighting; a break longer than the normal
    cadence (`OUTAGE_GRACE_DAYS`) is the bot's downtime, not the listing's,
    and is taken off. Without that, a month with the NAS off turned every
    listing seen again into a new round: replayed on a store last run 16 Nov,
    148 old listings came back as new on 19 Dec.
    """
    seen = fresh.last_seen or fresh.first_seen
    last = existing.last_seen or existing.first_seen
    if seen is None or last is None:
        return False
    silence = (seen - last).days
    if previous_run is not None and last <= previous_run < seen:
        silence -= max(0, (seen - previous_run).days - OUTAGE_GRACE_DAYS)
    old = existing.closing_date
    if old is not None:
        if old >= seen:
            return False
        if fresh.closing_date is not None:
            if fresh.closing_date < seen or fresh.closing_date <= old:
                return False
            return dated_gap_days > 0 and silence >= dated_gap_days
    return gap_days > 0 and silence >= gap_days


def reconcile(
    incoming: list[Job],
    existing: list[Job],
    *,
    threshold: float = 0.85,
    round_gap_days: int = DEFAULT_ROUND_GAP_DAYS,
    round_gap_days_dated: int = DEFAULT_ROUND_GAP_DAYS_DATED,
    run_dates: Iterable[date] = (),
) -> DedupeResult:
    """Stages 0-2. Returns rows to insert and rows to update in place.

    `run_dates` are the days the bot has fetched live (store.ingest_dates),
    so a new round is not read into the bot's own downtime.
    """
    survivors, stats = collapse_intra_run(incoming, threshold)
    runs = sorted(set(run_dates))

    source_index: dict[str, Job] = {}
    company_index: dict[str, list[Job]] = {}
    for job in existing:
        for sid in job.source_id_set:
            source_index[sid] = job
        if job.company_norm:
            company_index.setdefault(job.company_norm, []).append(job)

    result = DedupeResult(stats=stats)
    claimed: dict[str, Job] = {}

    for job in survivors:
        # Stage 1 -- exact, by native source id.
        match = _exact_match(job, source_index)
        matched_exactly = match is not None

        # Stage 2 -- fuzzy, cross-source.
        if match is None and job.company_norm:
            match = next(
                (c for c in company_index.get(job.company_norm, [])
                 if is_same_job(c, job, threshold)),
                None,
            )

        if match is None:
            result.to_insert.append(job)
            stats.new += 1
            # Make it visible to later jobs in this same batch.
            for sid in job.source_id_set:
                source_index[sid] = job
            if job.company_norm:
                company_index.setdefault(job.company_norm, []).append(job)
            continue

        if matched_exactly:
            stats.exact_matches += 1
        else:
            stats.fuzzy_matches += 1

        target = claimed.get(match.id, match)
        merged = _merge_onto_existing(target, job, round_gap_days,
                                      round_gap_days_dated,
                                      _previous_run(runs, job))
        claimed[match.id] = merged
        for sid in merged.source_id_set:
            source_index[sid] = merged

    result.to_update = list(claimed.values())
    return result


def _previous_run(runs: list[date], fresh: Job) -> date | None:
    """The newest run strictly before `fresh` was seen, from sorted dates."""
    seen = fresh.last_seen or fresh.first_seen
    if seen is None or not runs:
        return None
    i = bisect_left(runs, seen)
    return runs[i - 1] if i else None


def _merge_onto_existing(existing: Job, fresh: Job,
                         round_gap_days: int = DEFAULT_ROUND_GAP_DAYS,
                         round_gap_days_dated: int = DEFAULT_ROUND_GAP_DAYS_DATED,
                         previous_run: date | None = None,
                         ) -> Job:
    """Refresh computed fields from `fresh` while keeping the stored identity.

    Note what is NOT copied: status, applied_date and notes stay as they are on
    the stored record. store.update_computed() also excludes them from its SQL
    allowlist, so this is belt and braces.
    """
    existing.title = fresh.title or existing.title
    existing.company = fresh.company or existing.company
    existing.location = fresh.location or existing.location
    existing.company_norm = fresh.company_norm or existing.company_norm
    existing.title_norm = fresh.title_norm or existing.title_norm
    existing.location_city = fresh.location_city or existing.location_city
    existing.location_state = fresh.location_state or existing.location_state
    if fresh.location_bucket != "unknown":
        existing.location_bucket = fresh.location_bucket
    existing.norm_version = fresh.norm_version
    # Salary goes through the same stated-beats-estimated rule as absorb();
    # a stored figure quoted from an alert email must survive an Adzuna
    # re-fetch that only has a prediction.
    _absorb_salary(existing, fresh)
    if fresh.posted_date:
        existing.posted_date = fresh.posted_date
    # Before anything below moves last_seen or the deadline: is this the
    # position opened again? If so the round's facts are the fresh listing's.
    # The old deadline described a round that is over, and keeping it would
    # leave the row expired; a new round that states none has none.
    if starts_new_round(existing, fresh, round_gap_days, round_gap_days_dated,
                        previous_run):
        existing.round_started = fresh.last_seen or fresh.first_seen
        existing.closing_date = fresh.closing_date

    # A LATER deadline from a fresh fetch replaces the stored one: the round
    # was extended, or this is next year's round of the same program landing
    # on last year's row (same employer, same title, so it matches). Without
    # this the row kept its first deadline for ever, stayed expired, and a
    # recurring program could never be shown twice -- which is exactly what a
    # `not yet` mark is waiting for. An EARLIER one never overwrites: two
    # sources disagreeing is not evidence the deadline moved up.
    if (fresh.closing_date and existing.closing_date
            and fresh.closing_date > existing.closing_date):
        existing.closing_date = fresh.closing_date

    absorb(existing, fresh)
    return existing
