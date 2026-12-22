"""The Saturday digest and the urgent alert (docs/plan.md s9).

Section order was the plan's -- deadlines first -- until 2026-11-13. It is
now NEW FIRST, my call and backed by my own marks: a listing about to close
is usually filled, and what I apply to is what I was shown as new. The
closing section is still there, below the new ones, because a deadline this
week is still worth one line.

Two more departures from docs/plan.md s9, both forced by what the first live run
actually showed:

* s9 has "new and eligible" then "new but unclear". On real data those are
  0 and 0 -- across 435 stored listings the classifier returns `open` for
  four, all from one email, and `unknown` for 90%. A digest built only from
  s9's sections would arrive empty every week while genuinely interesting
  jobs sat in the sheet. So `unknown` gets its own ranked section rather
  than being lumped in with soft-gated listings, and the header states the
  count plainly instead of implying the shortlist is exhaustive.

* Every section is capped and the caps live in config.yaml. An uncapped
  "unknown" section is 376 rows long, which is not a digest, it is the
  database with extra steps.

Since 2026-11-17 every email is in two PARTS, my call: internships and
student programs first, then the other work (casual, part-time, junior).
Each part runs the same sections in the same order. See `PARTS`.

`penultimate_only`, `final_year` and `graduates_only` never appear here at
all. They stay in the sheet as the 2028 reconnaissance calendar (s2.3).
"""

from __future__ import annotations

import html
import os
from dataclasses import dataclass, field
from datetime import date, timedelta

from src.config import PROJECT_ROOT
from src.models import Job
from src.health import Health
from src.health import report as health_report
from src.notify import Message
from src.store import Store, to_date
from src import marks
from src.surfacing import (  # noqa: F401  (is_surfaced is re-exported)
    age_stretch,
    aged,
    hide_after_days,
    is_internship,
    listed_on,
    is_answered,
    is_back,
    is_expired,
    is_held,
    is_live,
    is_stale,
    is_surfaced,
)

#: alerts_sent.kind for "a digest showed this listing".
DIGEST_KIND = "digest"


#: Set by deploy/container-run.sh for the job it runs: where its logs go.
LOG_DIR_ENV = "INTERNSHIP_LOG_DIR"


def how_to_look(lines: int) -> str:
    """The command that shows what the last ingest did, for THIS host.

    Under systemd that is the journal. In the container there is no
    journalctl; the runner appends to data/logs/<unit>.log in the
    bind-mounted checkout, so the command is a `tail` run from there. The
    path is given relative to the checkout because I run it on the NAS,
    where the container's /app is somewhere else.
    """
    log_dir = os.environ.get(LOG_DIR_ENV)
    if not log_dir:
        return f"journalctl --user -u internship-ingest -n {lines}"
    try:
        # Forward slashes even on Windows: the command is for the NAS.
        shown = os.path.relpath(log_dir, PROJECT_ROOT).replace(os.sep, "/")
    except ValueError:
        shown = log_dir
    if shown.startswith(".."):
        shown = log_dir
    return (f"tail -n {lines} {shown}/internship-ingest.log"
            f"   (from the checkout on the NAS)")


BACK_PREFIX = "back-"
URGENT_KIND = "urgent"


def back_kind(job: Job, today: date) -> str:
    """alerts_sent.kind for "a digest offered this listing AGAIN".

    DIGEST_KIND cannot answer it: I marked the listing FROM a digest, so it
    is in that set already and always will be. So the kind names what it is
    back FOR -- the year, for `not yet`; the round, for one I applied to --
    and a position that opens three times is offered three times.
    """
    if job.status != "not_yet" and job.round_started is not None:
        return f"{BACK_PREFIX}{job.round_started.isoformat()}"
    return f"{BACK_PREFIX}{today.year}"


def urgent_kind(job: Job) -> str:
    """alerts_sent.kind for the urgent alert. Per round once there is more
    than one, or last round's alert would silence this round's deadline."""
    if job.round_started is None:
        return URGENT_KIND
    return f"{URGENT_KIND}-{job.round_started.isoformat()}"


def urgent_already_sent(store: Store, jobs: list[Job]) -> set[str]:
    sent = store.alerted_pairs(URGENT_KIND)
    return {j.id for j in jobs if (j.id, urgent_kind(j)) in sent}


def back_note(job: Job) -> str:
    """Why a listing is in the "open again" section, in my words."""
    if job.status == "not_yet":
        when = f" in {job.status_date:%Y}" if job.status_date else ""
        return f'you said "not yet"{when}'
    said = job.applied_date if job.status == "applied" else None
    said = said or job.status_date
    word = {"applied": "you applied", "rejected": "marked rejected",
            "interviewing": "marked interviewing"}.get(job.status, job.status)
    return f"{word} {said:%d %b %Y}" if said else word


#: Verdicts that file a listing for a later year rather than reject it.
FILED_VERDICTS = frozenset({"penultimate_only", "final_year", "graduates_only"})

VERDICT_LABEL = {
    "open": "open to your year level",
    "soft_penultimate": "penultimate preferred, but open",
    # Short, because it is on most rows: Adzuna and the alert emails send a
    # snippet, and a snippet rarely names a year (issue #3).
    "unknown": "year not stated",
}


def inferred_open(job: Job) -> bool:
    """`open` because the WHOLE listing was read and names no year, not
    because it says all students may apply.

    The classifier marks the difference in its confidence: an inference from
    silence is `low` (src/eligibility.py). It was a handful of watchlist rows
    until 2026-11-17; with LinkedIn's full text read (src/ingest/details.py)
    it is most of what `open` means, and "open to your year level" over a
    listing that never mentions a year is a claim nobody made. Of the first
    8 read, 6 were this. So it gets its own section and its own words.
    """
    return job.eligibility_verdict == "open" and job.eligibility_confidence == "low"


def verdict_label(job: Job) -> str:
    if inferred_open(job):
        return "full listing read, no year requirement in it"
    return VERDICT_LABEL.get(job.eligibility_verdict, job.eligibility_verdict)


#: The "new" sections that hold one verdict each, by section key: the
#: verdict their heading already names.
_SECTION_VERDICT = {
    "open": "open",
    "read": "read",
    "soft": "soft_penultimate",
    "unknown": "unknown",
}


def _verdict_kind(job: Job) -> str:
    """The verdict as the sections split it: `open` is two (inferred_open)."""
    return "read" if inferred_open(job) else job.eligibility_verdict


def row_verdict_label(job: Job, section_key: str) -> str:
    """The year-level label for one row, or "" where the heading says it.

    In the 12 December digest "year level not stated" was on every row of
    the internships part, so it stopped saying anything, and under the
    heading "New, year level not stated" it only repeated it (issue #3). A
    row never repeats its section's heading; in the sections that mix
    verdicts (closing, earlier, back, shortlisted) the label still shows,
    since there it tells the rows apart.
    """
    if _SECTION_VERDICT.get(section_key) == _verdict_kind(job):
        return ""
    return verdict_label(job)


#: The two halves of every email, in the order they are shown (DECIDED
#: 2026-11-17, my request: "sort the digest email into internships and non
#: internships"). The line is the role-level classifier's own -- `student`
#: against `entry` (surfacing.is_internship) -- so nothing is classified
#: twice. Internships lead and keep the full section caps; the other part's
#: caps are `internships.other_cap_share` of them.
INTERNSHIPS = "internships"
OTHER_WORK = "other"
PARTS = (INTERNSHIPS, OTHER_WORK)
PART_HEADING = {
    INTERNSHIPS: "Internships and student programs",
    OTHER_WORK: "Other work: casual, part-time and junior roles",
}


def part_of(job: Job) -> str:
    return INTERNSHIPS if is_internship(job) else OTHER_WORK


def other_cap(cap: int, config) -> int:
    """The cap a section gets in the "other work" part. Never below one: a
    part that can show nothing is a part that hides listings for good."""
    share = float(config.get("internships.other_cap_share", 0.5))
    return max(1, round(cap * share))


@dataclass
class Entry:
    """One thing to read: a listing, or one employer's program.

    WSP advertises a single summer program as a dozen listings, one per
    discipline, all closing the same day. As a dozen digest rows that is one
    decision occupying every slot of a capped section -- on 2026-09-19 ten
    consecutive places in the ranking were WSP at 52.8. `jobs` is best-scoring
    first; a plain listing is an Entry of one.
    """

    jobs: list[Job]

    @property
    def lead(self) -> Job:
        return self.jobs[0]

    @property
    def is_group(self) -> bool:
        return len(self.jobs) > 1


@dataclass
class Section:
    key: str
    heading: str
    blurb: str
    jobs: list[Job] = field(default_factory=list)
    total: int = 0          # before the cap, so the digest can say "+N more"
    #: What is rendered. `jobs` is the same listings, flat.
    entries: list[Entry] = field(default_factory=list)
    #: Which half of the email this sits in (PARTS). Two sections share each
    #: `key`, one per part; "" for a section built outside the split.
    part: str = ""

    def __post_init__(self):
        if not self.entries:
            self.entries = [Entry([job]) for job in self.jobs]

    @property
    def hidden(self) -> int:
        return max(0, self.total - len(self.jobs))


@dataclass
class ChangedPage:
    """A watchlist careers page whose hash moved (docs/plan.md s6).

    Deliberately NOT a Section: the payload is a nudge, not a listing. These
    are the employers nothing could be extracted from, so there is no title,
    no closing date and no score to rank on -- only "something changed at
    Cochlear, go look". Forcing it into the Job-shaped sections would mean
    inventing fields that do not exist.
    """

    name: str
    url: str
    changed_on: date | None = None
    listings: int = 0


@dataclass
class Digest:
    sections: list[Section]
    subject: str
    stats: dict[str, int]
    generated: date
    since: date | None
    sheet_url: str = ""
    changed_pages: list[ChangedPage] = field(default_factory=list)
    #: Days since any listing was last seen by an ingest, when that exceeds
    #: the configured cadence. None when the data is fresh. A failed ingest is
    #: otherwise visible only in the run log: the digest keeps arriving happily
    #: from a stale store, and "0 new" is the only tell.
    stale_days: int | None = None
    #: Ids that some earlier digest already showed. Only the closing section
    #: repeats a listing week to week, so only it says which ones are repeats.
    seen_before: frozenset[str] = frozenset()
    #: Per-source health (src/health.py). I read nothing else, so this is
    #: the only place a broken source can be reported.
    health: "Health | None" = None
    #: Where the applied / later / skip links send their mark: the bot's own
    #: inbox (src/marks.py). Empty when unconfigured, and then no links.
    mark_to: str = ""
    #: What my marks did since the last digest, by word: {"not yet": 3}.
    marked: dict[str, int] = field(default_factory=dict)
    #: Marks I sent that matched no listing, as I wrote them.
    unmatched_marks: list[str] = field(default_factory=list)
    #: The between-digests "new listings" email (build_fresh): the same rows
    #: and mark links, without the weekly footer.
    brief: bool = False
    #: Why each shown listing scored what it did, in a few words, by id
    #: (score.Scorer.brief). "score 56" alone tells me nothing (issue #4).
    why: dict[str, str] = field(default_factory=dict)

    @property
    def rendered_ids(self) -> list[str]:
        """Every listing this digest actually shows, for run_digest to record."""
        return [job.id for section in self.sections for job in section.jobs]

    @property
    def is_empty(self) -> bool:
        return (
            not any(section.jobs for section in self.sections)
            and not self.changed_pages
            # A digest whose only news is "the mailbox is down" must still
            # send. That is the week it matters most.
            and not (self.health and self.health.alarms)
            # Nor one whose only news is that a mark went nowhere.
            and not self.unmatched_marks
        )


def _open_and_unacted(job: Job, today: date) -> bool:
    """Nothing I have said rules it out TODAY. `not yet` rules it out for the
    year it was said in (surfacing.is_held), which is why this takes a date."""
    return not is_answered(job, today)


def marked_since(jobs: list[Job], since: date | None) -> dict[str, int]:
    """What my marks did since the last digest, by the word I used.

    The confirmation half of marking by email. I send a mark into a mailbox
    nothing replies from and read no run report, so without this the only
    evidence a mark worked is a listing's absence.
    """
    counts: dict[str, int] = {}
    for job in jobs:
        if job.status == "new" or job.status_date is None:
            continue
        if since is not None and job.status_date < since:
            continue
        word = marks.word_for(job.status)
        counts[word] = counts.get(word, 0) + 1
    return counts


def _days_left(job: Job, today: date) -> int | None:
    if job.closing_date is None:
        return None
    return (job.closing_date - today).days


def _rank(jobs: list[Job]) -> list[Job]:
    return sorted(jobs, key=lambda j: j.score, reverse=True)


def group_by_employer_deadline(jobs: list[Job]) -> list[list[Job]]:
    """Bucket by (employer, deadline), preserving the input order.

    Keyed on `company_norm` so "WSP" and "WSP Australia" group; a row with no
    normalised company keys on its own id rather than joining a bucket of
    unrelated employers with blank names.
    """
    order: list[tuple[str, date | None]] = []
    groups: dict[tuple[str, date | None], list[Job]] = {}
    for job in jobs:
        key = (job.company_norm or f"\x00{job.id}", job.closing_date)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(job)
    return [groups[key] for key in order]


def _entries(jobs: list[Job], group_min: int) -> list[Entry]:
    """Collapse one employer's same-deadline listings into a single entry.

    Only listings that STATE a deadline are grouped. A shared closing date is
    the evidence that twelve listings are one program; without it, two roles
    at one employer are just two roles, and merging them on the company name
    alone would fold a recruiter's whole unrelated book into one line.

    An entry takes the position of its first listing, so the section keeps
    whatever order it was given.
    """
    if group_min <= 1:
        return [Entry([job]) for job in jobs]
    out: list[Entry] = []
    placed: dict[tuple[str, date], Entry] = {}
    sizes = {
        (bucket[0].company_norm, bucket[0].closing_date): len(bucket)
        for bucket in group_by_employer_deadline(jobs)
    }
    for job in jobs:
        key = (job.company_norm, job.closing_date)
        groupable = (
            job.closing_date is not None and job.company_norm
            and sizes.get(key, 0) >= group_min
        )
        if not groupable:
            out.append(Entry([job]))
        elif key in placed:
            placed[key].jobs.append(job)
        else:
            placed[key] = Entry([job])
            out.append(placed[key])
    for entry in out:
        entry.jobs.sort(key=lambda j: -j.score)
    return out


def _section(key, heading, blurb, jobs, cap, group_min, part="") -> Section:
    """Cap counts ENTRIES, as the urgent cap counts emails: it protects
    attention, and an employer's twelve disciplines cost one glance."""
    entries = _entries(jobs, group_min)[:cap]
    shown = [job for entry in entries for job in entry.jobs]
    return Section(key, heading, blurb, shown, len(jobs), entries, part)


def _by_part(specs, config, group_min) -> list[Section]:
    """Each (key, heading, blurb, jobs, cap) as two sections, one per part:
    every internship section first, then the same run for the other work.
    The order of `jobs` is kept within each part."""
    return [
        _section(key, heading, blurb,
                 [j for j in jobs if part_of(j) == part],
                 cap if part == INTERNSHIPS else other_cap(cap, config),
                 group_min, part)
        for part in PARTS
        for key, heading, blurb, jobs, cap in specs
    ]


def build(
    store: Store,
    config,
    *,
    today: date | None = None,
    since: date | None = None,
) -> Digest:
    today = today or date.today()
    since = since if since is not None else store.get_last_digest()

    closing_days = int(config.get("digest.closing_within_days", 7))
    keep_closed = int(config.get("digest.keep_closed_shortlist_days", 14))
    group_min = int(config.get("digest.group_min", 3))
    hide_after = hide_after_days(config)
    stretch = age_stretch(config)
    caps = {
        "closing": int(config.get("digest.caps.closing", 15)),
        "open": int(config.get("digest.caps.open", 10)),
        "read": int(config.get("digest.caps.read", 10)),
        "soft": int(config.get("digest.caps.soft", 10)),
        "unknown": int(config.get("digest.caps.unknown", 10)),
        "earlier": int(config.get("digest.caps.earlier", 10)),
        "shortlisted": int(config.get("digest.caps.shortlisted", 15)),
        "back": int(config.get("digest.caps.back", 15)),
    }

    jobs = store.all_jobs()
    surfaced = [j for j in jobs if is_surfaced(j)]
    # Everything below is built from `live`, not `surfaced`: a listing whose
    # deadline has passed, or that nothing has seen in weeks, is not news.
    live = [j for j in surfaced if is_live(j, today, hide_after, stretch)]
    # I read only these emails and never mark anything in the sheet, so
    # "have I seen this?" cannot come from `status`. It comes from what the
    # digests themselves have shown.
    shown_before = frozenset(store.already_alerted(DIGEST_KIND))

    def is_new(job: Job) -> bool:
        # No previous digest means the first one covers everything currently
        # surfaced, rather than nothing.
        #
        # `>=`, with the shown-set doing the de-duplication. It was a strict
        # `>`, which lost a listing forever if it was ingested on a digest day
        # AFTER the digest ran (a catch-up boot starts both timers at once):
        # first_seen == since, so it was never "after" any watermark.
        if job.id in shown_before:
            return False
        return since is None or (job.first_seen is not None and job.first_seen >= since)

    closing_soon = [
        j for j in live
        if _open_and_unacted(j, today)
        and (days := _days_left(j, today)) is not None
        and 0 <= days <= closing_days
    ]
    closing_soon.sort(key=lambda j: (j.closing_date, -j.score))
    closing_ids = {j.id for j in closing_soon}

    def bucket(verdict: str) -> list[Job]:
        return _rank([
            j for j in live
            if j.eligibility_verdict == verdict
            and is_new(j)
            and _open_and_unacted(j, today)
            and not is_back(j, today)         # has its own section
            and j.id not in closing_ids       # already shown at the top
        ])

    new_soft, new_unknown = bucket("soft_penultimate"), bucket("unknown")
    # `open` is two different claims (inferred_open), shown apart.
    every_open = bucket("open")
    new_open = [j for j in every_open if not inferred_open(j)]
    new_read = [j for j in every_open if inferred_open(j)]

    # Live, not new this week, and never shown. Each "new" section is capped
    # at ten, so in a busy week most new listings are never shown at all, and
    # a listing that starts passing a gate after a rule change arrives with an
    # old first_seen. With the sheet unread, this is their only way in.
    earlier = _rank([
        j for j in live
        if not is_new(j)
        and j.id not in shown_before
        and _open_and_unacted(j, today)
        and not is_back(j, today)
        and j.id not in closing_ids
    ])

    # Answered once, and the answer has run out: `not yet` from an earlier
    # year, or a position I applied to that has opened again. Offered once
    # per year / per round; after that it is in the closing section when its
    # deadline comes up, like anything else I have not answered.
    offered = store.alerted_pairs(BACK_PREFIX)
    back = _rank([
        j for j in live
        if is_back(j, today)
        and (j.id, back_kind(j, today)) not in offered
        and j.id not in closing_ids
    ])

    shortlisted = _rank([
        j for j in surfaced
        if j.status == "shortlisted" and j.id not in closing_ids
        and not is_stale(j, today, hide_after, stretch)
        and not (is_expired(j, today) and -_days_left(j, today) > keep_closed)
    ])

    # New first (DECIDED 2026-11-13). The closing section used to lead; see
    # the module docstring for why it no longer does.
    # Each of these twice: once per part, internships first (PARTS).
    sections = _by_part([
        ("open", "New and open to your year level",
                 "The classifier found explicit language saying all students may apply.",
                 new_open, caps["open"]),
        ("read", "New, read in full: no year requirement",
                 "The whole listing was read and it names no year level. Better "
                 "than a guess, but nobody said first-years are welcome.",
                 new_read, caps["read"]),
        ("soft", "New, penultimate preferred but open",
                 "Worth a manual read — this is where the Arup-type wording lands.",
                 new_soft, caps["soft"]),
        ("unknown", "New, year level not stated",
                 "The listing text never said. Most postings are like this — it is "
                 "not evidence that you are eligible, or that you are not. "
                 "Newest and best first.",
                 new_unknown, caps["unknown"]),
        ("back", "Open again",
                 "You answered these once: not for your year group yet, or "
                 "you applied to an earlier round. They are being advertised "
                 "again. Tap applied when you have applied to THIS round.",
                 back, caps["back"]),
        ("closing", f"Closing within {closing_days} days",
                 "Last call. If one of these is still worth it, it cannot wait "
                 "a week.",
                 closing_soon, caps["closing"]),
        ("earlier", "Still open from earlier weeks, not shown before",
                 "Found before this week but never made it into a digest. Best first.",
                 earlier, caps["earlier"]),
        ("shortlisted", "Shortlisted, still not applied",
                 "The nag list.",
                 shortlisted, caps["shortlisted"]),
    ], config, group_min)

    # One population throughout: `live`. The footer used to count every
    # surfaced row, expired ones included, under sections that showed only
    # unacted ones -- two different denominators on one page.
    not_surfaced = [j for j in jobs if not is_surfaced(j)]
    filed_year = sum(
        1 for j in not_surfaced if j.eligibility_verdict in FILED_VERDICTS
    )
    stats = {
        "new": sum(1 for j in live if is_new(j)),
        "surfaced": len(live),
        "stored": len(jobs),
        "applied": sum(1 for j in jobs if j.status == "applied"),
        "shortlisted": sum(1 for j in jobs if j.status == "shortlisted"),
        "not_yet": sum(1 for j in jobs if is_held(j, today)),
        # Was one number, `filed_for_2028`, labelled "penultimate/graduate-
        # only" but counting every unsurfaced row -- professional and
        # off-topic ones too, which are most of them.
        "filed_year": filed_year,
        "filed_other": len(not_surfaced) - filed_year,
        "hidden": len(surfaced) - len(live),
        "with_deadline": sum(1 for j in live if j.closing_date),
    }

    urgent = len(closing_soon)
    subject = (
        f"{stats['new']} new · {urgent} closing soon"
        if urgent else f"{stats['new']} new listings"
    )

    return Digest(
        sections=sections,
        subject=f"[internships] {subject}",
        stats=stats,
        generated=today,
        since=since,
        sheet_url=_sheet_url(config),
        changed_pages=changed_pages(store, config, today=today, since=since),
        stale_days=_staleness(jobs, config, today=today),
        seen_before=shown_before,
        health=health_report(store, config, today=today, since=since),
        mark_to=mark_address(),
        marked=marked_since(jobs, since),
        unmatched_marks=marks.unmatched_since(store, since),
        why=_score_whys(sections, config, today),
    )


def _score_whys(sections: list[Section], config, today: date) -> dict[str, str]:
    """Scorer.brief for every listing the sections show.

    Worked out here rather than stored: it names "closes Fri", which is only
    true this week, and everything that depends on today's date is computed
    at read time.
    """
    from src.score import Scorer

    scorer = Scorer(config, today=today)
    return {job.id: scorer.brief(job)
            for section in sections for job in section.jobs}


def record_shown(store: Store, digest: Digest) -> int:
    """Remember what this digest showed. Call only after a real send.

    A dry run must not record: it would mark listings as seen that I never
    saw, and they would never be offered again.
    """
    for job_id in digest.rendered_ids:
        store.record_alert(job_id, digest.generated, DIGEST_KIND)
    for section in digest.sections:
        if section.key == "back":
            for job in section.jobs:
                store.record_alert(job.id, digest.generated,
                                   back_kind(job, digest.generated))
    return len(digest.rendered_ids)


def _marked_line(digest: Digest) -> str:
    """"1 applied · 3 not yet · 1 skip", in the order the links appear."""
    order = [marks.label(a) for a in marks.LINK_ACTIONS]
    words = sorted(digest.marked, key=lambda w: (order.index(w) if w in order else 99, w))
    return " · ".join(f"{digest.marked[w]} {w}" for w in words)


def _staleness(jobs: list[Job], config, *, today: date) -> int | None:
    """Days since the last ingest saw anything, if that is longer than it
    should be.

    Ingest runs Mon/Wed/Fri/Sat, so more than a few days without a single row
    being re-seen means it has not run -- an expired app password, an
    exhausted quota, a broken checkout. None of that reaches the reader: the
    digest sends happily from the stale store, and only `0 new` hints at it.
    `last_seen` is stamped on every row an ingest matches, so its maximum is
    the last time the pipeline ran and got answers.
    """
    threshold = int(config.get("digest.stale_after_days", 5))
    if threshold <= 0:
        return None
    seen = [j.last_seen for j in jobs if j.last_seen]
    if not seen:
        return None
    days = (today - max(seen)).days
    return days if days > threshold else None


def changed_pages(store, config, *, today: date, since: date | None) -> list[ChangedPage]:
    """Watchlist careers pages that moved since the last digest.

    Read from watchlist_state rather than from the ingest run, so a page that
    changed on Wednesday still appears in Saturday's digest. The ingest that
    noticed it has long since exited.
    """
    try:
        rows = store.all_watchlist_state()
    except Exception:
        return []                        # pre-Phase-9 store; nothing to report
    if not rows:
        return []

    from src.watchlist import employers as watchlist_employers

    display = {e.slug: e.name for e in watchlist_employers(config)}
    # With no previous digest, "since the last one" means the last week rather
    # than all history -- otherwise the first digest after this phase ships
    # lists every employer at once.
    cutoff = since or (today - timedelta(days=7))
    limit = int(config.get("watchlist_check.digest_limit", 8))

    out = []
    for row in rows:
        changed_on = to_date(row.get("last_changed"))
        if changed_on is None or changed_on <= cutoff:
            continue
        # A page we could extract listings from has already contributed them to
        # the ranked sections above. Repeating it here as a bare "go look" is
        # noise, and worse, it reads as if the listings were missed.
        if row.get("listing_count"):
            continue
        slug = row.get("slug", "")
        out.append(ChangedPage(
            name=display.get(slug, slug.replace("-", " ")),
            url=row.get("url", ""),
            changed_on=changed_on,
            listings=int(row.get("listing_count") or 0),
        ))
    out.sort(key=lambda p: (p.changed_on or today), reverse=True)
    return out[:limit]


def _sheet_url(config=None) -> str:
    """The sheet's link for the footer -- only while the sync runs. Since I
    turned it off (2026-11-17) the sheet stops at that day, and a link under
    this week's listings would offer a stale copy as if it were current."""
    from src.config import Config
    if config is not None and not config.get("sheets.enabled", False):
        return ""
    sheet_id = Config.secret("SHEET_ID", required=False)
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit" if sheet_id else ""


def mark_address() -> str:
    """The bot's own inbox, which src/ingest/marks.py reads back."""
    from src.config import Config
    return Config.secret("GMAIL_ADDRESS", required=False) or ""


def _mark_links_html(mark_to: str, jobs: list[Job]) -> str:
    """applied · later · not yet · skip, each a mailto: with the mark
    pre-filled.

    Drawn as buttons (marks.button_html), because these are tapped on a
    phone. Several jobs make ONE button per action covering all of them,
    labelled so: an employer's twelve disciplines are one decision, and one
    tap. The label sits on its own line so the four buttons keep one row.
    """
    if not mark_to:
        return ""
    buttons = "".join(marks.button_html(mark_to, action, jobs)
                      for action in marks.LINK_ACTIONS)
    label = (f'<div style="color:#757575;font-size:12px;margin-bottom:4px">'
             f'all {len(jobs)} roles:</div>' if len(jobs) > 1 else "")
    return f'<div style="margin-top:8px">{label}{buttons}</div>'


# -- rendering ---------------------------------------------------------------

def _relocation_note(job: Job) -> str:
    """Shown only when it changes the decision.

    A Sydney role needs no note, and neither does the silence that most
    out-of-range rows carry -- flagging "no relocation stated" on 500 listings
    is noise. What is worth a line is the rare ad that says it pays, because
    that is the difference between a job I can take and one I cannot.
    """
    from src.relocation import PROVIDED, REFUSED, needs_relocation

    if not needs_relocation(job.location_bucket):
        return ""
    if job.relocation_support == PROVIDED:
        return "relocation support stated"
    if job.relocation_support == REFUSED:
        return "relocation NOT provided"
    return ""


def _deadline_note(job: Job, today: date) -> str:
    days = _days_left(job, today)
    if days is None:
        return ""
    if days < 0:
        return f"closed {abs(days)}d ago"
    if days == 0:
        return "CLOSES TODAY"
    return f"closes in {days}d ({job.closing_date:%a %d %b})"


def _age_note(job: Job, today: date) -> str:
    """"listed 2d ago", while that is recent enough to act on.

    The reason given for each row never said how long it had been up,
    which is the thing I now sort on. Silent past three weeks: an old date
    on every backlog row is noise.
    """
    listed = listed_on(job)
    if listed is None:
        return ""
    age = (today - listed).days
    if age < 0 or age > 21:
        return ""
    return "listed today" if age == 0 else f"listed {age}d ago"


def _seen_tag(section: Section, entry: Entry, digest: Digest) -> str:
    """NEW / seen before, on the closing section only.

    It is the one section that repeats a listing week to week -- correctly, a
    deadline should not be shown once and dropped -- so it is the one place
    the reader otherwise re-triages what I have already decided about.
    """
    if section.key == "back":
        return f"  [{back_note(entry.lead)}]"
    if section.key != "closing":
        return ""
    if any(is_back(job, digest.generated) for job in entry.jobs):
        return f"  [open again — {back_note(entry.lead)}]"
    if all(job.id in digest.seen_before for job in entry.jobs):
        return "  [seen before]"
    return "  [NEW]"


def render_text(digest: Digest) -> str:
    title = "new listings" if digest.brief else "internship digest"
    lines = [f"{title} — {digest.generated:%a %d %b %Y}"]
    if digest.since:
        lines.append(f"new since {digest.since:%d %b}")
    if digest.mark_to:
        # The example uses a placeholder, not a real id: this text is what a
        # reply quotes back, and src/marks.py stops reading at the quote.
        lines.append("reply to mark a listing: applied <id> / later <id> / "
                     "not yet <id> / skip <id>")
        lines.append("not yet = wrong year group, show it again next year. "
                     "skip = never.")
    lines.append("")
    if digest.unmatched_marks:
        lines.append("!! A mark you sent matched no listing, so nothing was changed:")
        lines += [f"   {m}" for m in digest.unmatched_marks]
        lines.append("   Check the id against the listing and send it again.")
        lines.append("")

    # First, before anything it might be an explanation for: a thin digest
    # built on stale data reads like a quiet week rather than like a broken
    # ingest.
    if digest.stale_days is not None:
        lines.append(f"!! Nothing has been ingested for {digest.stale_days} days — "
                     f"this digest is built on stale data.")
        lines.append(f"   {how_to_look(40)}")
        lines.append("")

    if digest.health and digest.health.alarms:
        lines.append("!! A SOURCE IS DOWN — listings are being missed:")
        for alarm in digest.health.alarms:
            lines.append(f"   - {alarm}")
        lines.append(f"   {how_to_look(60)}")
        lines.append("")

    part = ""
    for section in digest.sections:
        if not section.jobs:
            continue
        if section.part and section.part != part:
            part = section.part
            lines.append("=" * 68)
            lines.append(PART_HEADING[part].upper())
            lines.append("=" * 68)
            lines.append("")
        lines.append(f"{section.heading.upper()}  ({section.total})")
        lines.append("-" * 68)
        for entry in section.entries:
            job = entry.lead
            note = _deadline_note(job, digest.generated)
            tag = _seen_tag(section, entry, digest)
            if entry.is_group:
                lines.append(f"  {job.score:5.1f}  {job.company or '?'} — "
                             f"{len(entry.jobs)} roles, one deadline{tag}")
            else:
                lines.append(f"  {job.score:5.1f}  {job.company or '?'} — {job.title}{tag}")
            detail = "  ".join(x for x in (
                job.location or "location unknown",
                _relocation_note(job),
                row_verdict_label(job, section.key),
                _age_note(job, digest.generated),
                note,
                f"why: {digest.why[job.id]}" if digest.why.get(job.id) else "",
            ) if x)
            lines.append(f"         {detail}")
            if entry.is_group:
                for member in entry.jobs:
                    lines.append(f"         - {member.title}"
                                 + (f"  id {marks.short_id(member)}" if digest.mark_to else ""))
                    lines.append(f"           {member.url}")
            else:
                if job.eligibility_evidence:
                    lines.append(f"         evidence: {job.eligibility_evidence[:100]}")
                lines.append(f"         {job.url}")
                if digest.mark_to:
                    lines.append(f"         id {marks.short_id(job)}")
            lines.append("")
        if section.hidden:
            lines.append(f"  … {section.hidden} more not shown")
        lines.append("")

    # Last, and deliberately so. docs/plan.md s9 orders the digest by urgency and
    # this is reconnaissance: a careers page that changed is a lead, not a
    # deadline.
    if digest.changed_pages:
        lines.append(f"CAREERS PAGES THAT CHANGED  ({len(digest.changed_pages)})")
        lines.append("-" * 68)
        lines.append("  Nothing could be read off these automatically — the hash")
        lines.append("  moved, which is the signal to go and look.")
        lines.append("")
        for page in digest.changed_pages:
            when = f"{page.changed_on:%a %d %b}" if page.changed_on else ""
            lines.append(f"  {page.name}{('  — ' + when) if when else ''}")
            lines.append(f"         {page.url}")
        lines.append("")

    if digest.is_empty:
        lines.append("Nothing new to show this week.")
        lines.append("")

    if digest.brief:
        lines.append("The rest, and anything closing, is in Saturday's digest.")
        return "\n".join(lines)

    s = digest.stats
    lines.append("-" * 68)
    lines.append(
        f"{s['new']} new · {s['surfaced']} worth looking at · {s['applied']} applied · "
        f"{s['shortlisted']} shortlisted · {s.get('not_yet', 0)} not yet"
    )
    if digest.marked:
        lines.append(f"marks received since the last digest: {_marked_line(digest)}")
    lines.append(
        f"{s['filed_year']} filed as penultimate/graduate-only for 2028 · "
        f"{s['filed_other']} filed as not a student or engineering role"
    )
    lines.append(
        f"{s['hidden']} left out as closed or not seen by any source in weeks"
    )
    lines.append(
        f"{s['with_deadline']}/{s['surfaced']} have a stated closing date — "
        f"the email sources and the employer watchlist supply one; Adzuna never does"
    )
    if digest.health:
        if digest.health.healthy_line:
            lines.append(f"sources: {digest.health.healthy_line}")
        for note in digest.health.notes:
            lines.append(f"note: {note}")
    if digest.sheet_url:
        lines.append(digest.sheet_url)
    return "\n".join(lines)


def _esc(value: str) -> str:
    return html.escape(value or "", quote=True)


def render_html(digest: Digest) -> str:
    """Plain HTML, no images, no external CSS (docs/plan.md s9).

    Inline styles only: Gmail strips <style> blocks in some clients, and this
    has to be readable on a phone on a Saturday morning.

    Dark mode (issue #6, docs/design-notes.md "Dark mode"): mail clients
    recolour this themselves, so every colour has to survive being
    inverted, either whole or only where it is light. The lightest grey
    for text is #757575, 4.6:1 on white; #888 was 3.5:1. There is
    deliberately no `color-scheme` meta: declaring dark support without
    dark styles would let Apple Mail put this dark text on a dark
    background.
    """
    body = [
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,'
        'sans-serif;font-size:15px;line-height:1.45;color:#1a1a1a;max-width:680px">',
        f'<h2 style="margin:0 0 2px;font-size:18px">'
        f'{"New listings" if digest.brief else "Internship digest"}</h2>',
        f'<div style="color:#666;font-size:13px;margin-bottom:18px">'
        f'{digest.generated:%A %d %B %Y}'
        + (f' · new since {digest.since:%d %b}' if digest.since else '')
        + '</div>',
    ]
    if digest.mark_to:
        body.append(
            '<div style="color:#666;font-size:13px;margin:-12px 0 18px">'
            'Under each listing: <b>applied</b> · <b>later</b> · '
            '<b>not yet</b> · <b>skip</b>. '
            'Tap one and send the email it opens; the listing stops showing up. '
            '<b>not yet</b> is for the wrong year group: it comes back next '
            'year. <b>skip</b> is for good.'
            '</div>'
        )
    if digest.unmatched_marks:
        body.append(
            '<div style="border:1px solid #b26a00;background:#fff8e6;color:#7a4a00;'
            'padding:10px 12px;border-radius:4px;margin-bottom:18px">'
            '<b>A mark you sent matched no listing</b>, so nothing was changed:'
            '<br>' + "<br>".join(f"<code>{_esc(m)}</code>"
                                 for m in digest.unmatched_marks)
            + '<br>Check the id against the listing and send it again.</div>'
        )

    if digest.stale_days is not None:
        body.append(
            '<div style="border:1px solid #b00020;background:#fdf3f4;color:#b00020;'
            'padding:10px 12px;border-radius:4px;margin-bottom:18px">'
            f'Nothing has been ingested for {digest.stale_days} days — this digest '
            'is built on stale data.<br>'
            f'<span style="color:#666;font-size:13px">{_esc(how_to_look(40))}'
            '</span></div>'
        )

    if digest.health and digest.health.alarms:
        body.append(
            '<div style="border:1px solid #b00020;background:#fdf3f4;color:#b00020;'
            'padding:10px 12px;border-radius:4px;margin-bottom:18px">'
            '<b>A source is down — listings are being missed.</b><ul '
            'style="margin:6px 0 6px;padding-left:18px">'
            + "".join(f"<li>{_esc(a)}</li>" for a in digest.health.alarms)
            + f'</ul><span style="color:#666;font-size:13px">{_esc(how_to_look(60))}'
            '</span></div>'
        )

    part = ""
    for section in digest.sections:
        if not section.jobs:
            continue
        if section.part and section.part != part:
            part = section.part
            # Mid-grey, not near-black (issue #6): Gmail on Android darkens
            # only an email's light parts, and a #1a1a1a bar vanished into
            # the dark background it put around it. Inverted whole, as Gmail
            # on iOS does, this becomes a light bar with dark text.
            body.append(
                '<div style="margin:26px 0 0;padding:6px 10px;background:#3c4043;'
                'color:#fff;font-size:14px;font-weight:600;border-radius:3px">'
                f'{_esc(PART_HEADING[part])}</div>'
            )
        accent = "#b00020" if section.key == "closing" else "#1a1a1a"
        body.append(
            f'<h3 style="margin:22px 0 2px;font-size:15px;color:{accent}">'
            f'{_esc(section.heading)} '
            f'<span style="color:#757575;font-weight:normal">({section.total})</span></h3>'
        )
        body.append(
            f'<div style="color:#666;font-size:13px;margin-bottom:10px">'
            f'{_esc(section.blurb)}</div>'
        )
        for entry in section.entries:
            job = entry.lead
            note = _deadline_note(job, digest.generated)
            note_html = (
                f'<span style="color:#b00020;font-weight:600">{_esc(note)}</span>'
                if note and "closed" not in note else _esc(note)
            )
            tag = _seen_tag(section, entry, digest).strip().strip("[]")
            tag_html = (
                f' <span style="color:{"#0a7d33" if tag == "NEW" else "#757575"};'
                f'font-size:12px;font-weight:600">{_esc(tag)}</span>' if tag else ''
            )
            age = _age_note(job, digest.generated)
            # Joined, not concatenated: the year label is often "" now
            # (row_verdict_label), and the line must not start with " · ".
            detail = " · ".join(x for x in (
                _esc(row_verdict_label(job, section.key)
                     if job.eligibility_verdict in VERDICT_LABEL else ""),
                f'<span style="color:#0a7d33">{_esc(age)}</span>' if age else "",
                note_html if note else "",
            ) if x)
            if entry.is_group:
                head = (
                    f'<div style="font-weight:600">{_esc(job.company or "?")} — '
                    f'{len(entry.jobs)} roles, one deadline{tag_html}</div>'
                )
                members = '<ul style="margin:6px 0 0;padding-left:18px">' + "".join(
                    f'<li><a href="{_esc(m.url)}" style="color:#0b57d0;'
                    f'text-decoration:none">{_esc(m.title)}</a></li>'
                    for m in entry.jobs
                ) + '</ul>'
            else:
                head = (
                    f'<div><a href="{_esc(job.url)}" '
                    f'style="color:#0b57d0;text-decoration:none;font-weight:600">'
                    f'{_esc(job.title)}</a>{tag_html}</div>'
                )
                members = ''
            body.append(
                '<div style="padding:10px 0;border-top:1px solid #eee">'
                + head
                + (f'<div style="color:#333">{_esc(job.company or "?")}'
                   if not entry.is_group else '<div style="color:#333">')
                + f'<span style="color:#757575">{"" if entry.is_group else " · "}'
                f'{_esc(job.location or "location unknown")}'
                f' · score {job.score:.0f}'
                + (f': {_esc(digest.why[job.id])}' if digest.why.get(job.id) else '')
                + '</span></div>'
                + (f'<div style="color:#0a7d33;font-size:13px">'
                   f'{_esc(_relocation_note(job))}</div>'
                   if _relocation_note(job) else '')
                + (f'<div style="color:#666;font-size:13px">{detail}</div>'
                   if detail else '')
                + (f'<div style="color:#757575;font-size:12px">'
                   f'{_esc(job.eligibility_evidence[:140])}</div>'
                   if job.eligibility_evidence and not entry.is_group else '')
                + members
                + _mark_links_html(digest.mark_to, entry.jobs)
                + '</div>'
            )
        if section.hidden:
            body.append(
                f'<div style="color:#757575;font-size:13px;padding-top:6px">'
                f'… {section.hidden} more not shown</div>'
            )

    if digest.changed_pages:
        body.append(
            '<h3 style="margin:22px 0 2px;font-size:15px">Careers pages that '
            'changed <span style="color:#757575;font-weight:normal">'
            f'({len(digest.changed_pages)})</span></h3>'
            '<div style="color:#666;font-size:13px;margin-bottom:10px">'
            'Nothing could be read off these automatically — the page changed, '
            'which is the signal to go and look.</div>'
        )
        for page in digest.changed_pages:
            when = f"{page.changed_on:%a %d %b}" if page.changed_on else ""
            body.append(
                '<div style="padding:8px 0;border-top:1px solid #eee">'
                f'<a href="{_esc(page.url)}" style="color:#0b57d0;'
                f'text-decoration:none;font-weight:600">{_esc(page.name)}</a>'
                + (f'<span style="color:#757575;font-size:13px"> · changed '
                   f'{_esc(when)}</span>' if when else '')
                + '</div>'
            )

    if digest.is_empty:
        body.append('<p>Nothing new to show this week.</p>')

    if digest.brief:
        body.append('<div style="color:#757575;font-size:12px;margin-top:16px">'
                    "The rest, and anything closing, is in Saturday's digest."
                    '</div></div>')
        return "\n".join(body)

    s = digest.stats
    body.append('<hr style="border:0;border-top:1px solid #ddd;margin:24px 0 12px">')
    body.append(
        f'<div style="color:#666;font-size:13px">'
        f"<b>{s['new']}</b> new · <b>{s['surfaced']}</b> worth looking at · "
        f"<b>{s['applied']}</b> applied · <b>{s['shortlisted']}</b> shortlisted · "
        f"<b>{s.get('not_yet', 0)}</b> not yet<br>"
        + (f"marks received since the last digest: {_esc(_marked_line(digest))}<br>"
           if digest.marked else "") +
        f"{s['filed_year']} filed as penultimate/graduate-only for 2028 · "
        f"{s['filed_other']} filed as not a student or engineering role<br>"
        f"{s['hidden']} left out as closed or not seen by any source in weeks<br>"
        f"{s['with_deadline']}/{s['surfaced']} have a stated closing date; the email "
        f"sources and the employer watchlist supply one, Adzuna never does</div>"
    )
    if digest.health and (digest.health.healthy_line or digest.health.notes):
        bits = ([f"sources: {digest.health.healthy_line}"]
                if digest.health.healthy_line else [])
        bits += [f"note: {n}" for n in digest.health.notes]
        body.append(
            '<div style="color:#757575;font-size:12px;margin-top:8px">'
            + "<br>".join(_esc(b) for b in bits) + '</div>'
        )
    if digest.sheet_url:
        body.append(
            f'<p><a href="{_esc(digest.sheet_url)}" style="color:#0b57d0">'
            f'Open the sheet</a></p>'
        )
    body.append("</div>")
    return "\n".join(body)


def as_message(digest: Digest) -> Message:
    return Message(
        subject=digest.subject,
        html=render_html(digest),
        text=render_text(digest),
    )


# -- new listings, between digests -------------------------------------------

#: Python's weekday(): Saturday, when the weekly digest itself goes out.
_SATURDAY = 5


def fresh_settings(config) -> dict:
    return {
        "enabled": bool(config.get("digest.fresh.enabled", True)),
        "max_age_days": int(config.get("digest.fresh.max_age_days", 7)),
        "cap": int(config.get("digest.fresh.cap", 10)),
        "skip_weekdays": [int(d) for d in
                          (config.get("digest.fresh.skip_weekdays", [_SATURDAY]) or [])],
    }


def build_fresh(store: Store, config, *, today: date | None = None) -> Digest:
    """The listings that went up this week and that no email has shown yet.

    DECIDED 2026-11-13, my words: "recency is very important for
    applications with such high competition". The ranking already put new
    listings first, but only on Saturday: one found by Monday's ingest waited
    five days to be shown, and of the 10 applications I had made, 8 were to
    listings I first saw as new. So each ingest now sends what it found.

    In the same two parts as the digest (PARTS): internships up to `cap`,
    other work up to its share of it.

    Same population rules as the digest's "new" sections -- live, unanswered,
    never shown -- narrowed to listings actually listed within
    `max_age_days` (surfacing.listed_on), so the first run does not empty
    the backlog into my inbox and a rule change that surfaces old rows does
    not announce them as new. Best first, and score already favours the
    newest.

    What this shows is recorded exactly as a digest's rows are
    (record_shown), so Saturday's digest carries on from here instead of
    repeating it.
    """
    today = today or date.today()
    settings = fresh_settings(config)
    hide_after = hide_after_days(config)
    stretch = age_stretch(config)
    shown_before = frozenset(store.already_alerted(DIGEST_KIND))

    def is_fresh(job: Job) -> bool:
        # An internship is "new" for `stretch` times as long, as in the score.
        listed = listed_on(job)
        return (listed is not None
                and 0 <= (today - listed).days <= aged(settings["max_age_days"], job, stretch))

    fresh = _rank([
        j for j in store.all_jobs()
        if is_live(j, today, hide_after, stretch)
        and j.id not in shown_before
        and _open_and_unacted(j, today)
        and not is_back(j, today)             # the digest's "open again" explains those
        and is_fresh(j)
    ])
    sections = _by_part([(
        "fresh", "New since the last email",
        "Listed in the last few days and not shown to you before. Newest "
        "and best first.",
        fresh, settings["cap"],
    )], config, int(config.get("digest.group_min", 3)))
    shown = sum(len(section.entries) for section in sections)
    hidden = sum(section.hidden for section in sections)
    more = f" (+{hidden} more on Saturday)" if hidden else ""
    return Digest(
        sections=sections,
        subject=f"[internships] {shown} new listing{'s' if shown != 1 else ''}{more}",
        stats={},
        generated=today,
        since=None,
        mark_to=mark_address(),
        brief=True,
        why=_score_whys(sections, config, today),
    )


def send_fresh(store: Store, config, mailer, *, today: date | None = None) -> Digest | None:
    """Send the new-listings email if there is anything to put in it.

    Not on the digest's own day (`skip_weekdays`): Saturday's 07:30 ingest is
    ninety minutes ahead of the digest, which shows the same rows with
    everything else around them. Recorded only on a real send, like every
    other email here.
    """
    today = today or date.today()
    settings = fresh_settings(config)
    if not settings["enabled"] or today.weekday() in settings["skip_weekdays"]:
        return None
    digest = build_fresh(store, config, today=today)
    if not digest.rendered_ids:
        return None
    mailer.send(as_message(digest))
    if not getattr(mailer, "dry_run", False):
        record_shown(store, digest)
    return digest


# -- urgent alert ------------------------------------------------------------

def urgent_candidates(
    jobs: list[Job], config, *, today: date | None = None, already_sent=frozenset()
) -> list[Job]:
    """Listings worth interrupting for: surfaced, unacted, closing very soon.

    docs/plan.md s9 says `eligible` or `unclear`; here that is SURFACED_VERDICTS,
    which additionally covers `unknown`. That is deliberate given the data --
    excluding `unknown` would mean the urgent path never fires at all.
    """
    today = today or date.today()
    window = int(config.get("scoring.closing_urgency.urgent_days", 5))
    out = [
        j for j in jobs
        if is_live(j, today, hide_after_days(config), age_stretch(config))
        and _open_and_unacted(j, today)
        and j.id not in already_sent
        and (days := _days_left(j, today)) is not None
        and 0 <= days <= window
    ]
    return sorted(out, key=lambda j: (j.closing_date, -j.score))


@dataclass
class UrgentAlert:
    """One employer's roles sharing one deadline — i.e. one email."""

    company: str
    closing_date: date | None
    jobs: list[Job] = field(default_factory=list)


def group_urgent(jobs: list[Job]) -> list[UrgentAlert]:
    """One alert per (employer, deadline), preserving the input order.

    WSP advertises a single summer program as twelve separate listings, one
    per discipline; AECOM does the same with six. Ungrouped that is eighteen
    emails carrying two decisions, and the marginal information in the
    fourteenth is zero. The urgent path exists to INTERRUPT, and something
    that interrupts eighteen times running is not an interruption -- it is
    the thing you make a filter for, which costs the alert that mattered.

    Keyed on `company_norm` so "WSP" and "WSP Australia" group; a row with no
    normalised company keys on its own id rather than joining a bucket of
    unrelated employers with blank names.
    """
    return [
        UrgentAlert(company=bucket[0].company, closing_date=bucket[0].closing_date,
                    jobs=bucket)
        for bucket in group_by_employer_deadline(jobs)
    ]


def _urgent_one(job: Job, note: str, mark_to: str = "") -> tuple[str, str]:
    """The original three-line body (docs/plan.md s9), unchanged."""
    text = "\n".join([
        f"{job.title}",
        f"{job.company or '?'} · {job.location or 'location unknown'} · {note}",
        job.url,
    ])
    html_body = (
        f'<div style="font-weight:600;font-size:16px">{_esc(job.title)}</div>'
        f'<div>{_esc(job.company or "?")} · {_esc(job.location or "location unknown")} · '
        f'<span style="color:#b00020;font-weight:600">{_esc(note)}</span></div>'
        f'<p><a href="{_esc(job.url)}" style="color:#0b57d0">{_esc(job.url)}</a></p>'
        + _mark_links_html(mark_to, [job])
    )
    if mark_to:
        text += f"\nid {marks.short_id(job)}"
    return text, html_body


def _urgent_many(alert: UrgentAlert, note: str, mark_to: str = "") -> tuple[str, str]:
    """One employer, one deadline, several roles. Best-scoring first."""
    jobs = sorted(alert.jobs, key=lambda j: -j.score)
    company = alert.company or "?"

    lines = [f"{company} · {len(jobs)} roles · {note}", ""]
    for job in jobs:
        lines += [job.title, f"  {job.location or 'location unknown'}", f"  {job.url}"]
        if mark_to:
            lines.append(f"  id {marks.short_id(job)}")
        lines.append("")

    html_parts = [
        f'<div style="font-weight:600;font-size:16px">{_esc(company)} — '
        f'{len(jobs)} roles</div>'
        f'<div style="color:#b00020;font-weight:600">{_esc(note)}</div>'
        '<ul style="padding-left:18px">'
    ]
    for job in jobs:
        html_parts.append(
            f'<li style="margin-bottom:10px">'
            f'<a href="{_esc(job.url)}" style="color:#0b57d0;font-weight:600">'
            f'{_esc(job.title)}</a>'
            f'<div style="color:#555">{_esc(job.location or "location unknown")}</div>'
            + _mark_links_html(mark_to, [job])
            + '</li>'
        )
    html_parts.append("</ul>")
    html_parts.append(_mark_links_html(mark_to, jobs))     # one tap for the lot
    return "\n".join(lines).rstrip() + "\n", "".join(html_parts)


def urgent_message(alert: UrgentAlert, today: date, mark_to: str | None = None) -> Message:
    """Subject carries the whole point (docs/plan.md s9)."""
    first = alert.jobs[0]
    note = _deadline_note(first, today)
    company = alert.company or "unknown"
    mark_to = mark_address() if mark_to is None else mark_to

    if len(alert.jobs) == 1:
        subject = f"[URGENT] {company} — {note}"
        text, body = _urgent_one(first, note, mark_to)
    else:
        subject = f"[URGENT] {company} — {len(alert.jobs)} roles — {note}"
        text, body = _urgent_many(alert, note, mark_to)

    html_body = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,'
        f'sans-serif;font-size:15px">{body}</div>'
    )
    return Message(subject=subject, html=html_body, text=text)


def send_urgent(store: Store, jobs: list[Job], config, mailer, *,
                today: date | None = None) -> list[UrgentAlert]:
    """Fire urgent alerts for anything not already alerted.

    The cap counts EMAILS, not listings: it exists to protect attention, and
    an employer's twelve disciplines cost the reader one glance, not twelve.
    Grouping is what makes that distinction meaningful -- before it, a cap of
    five silently meant "five of WSP's twelve, then nothing else".
    """
    today = today or date.today()
    if not config.get("digest.urgent_enabled", True):
        return []
    already = urgent_already_sent(store, jobs)
    limit = int(config.get("digest.caps.urgent_per_run", 5))

    candidates = urgent_candidates(jobs, config, today=today, already_sent=already)

    sent = []
    for alert in group_urgent(candidates)[:limit]:
        mailer.send(urgent_message(alert, today))
        # Only a real send counts. Recording a dry run would mark the deadline
        # as already-notified and permanently suppress the alert that matters.
        # Every job in the group is recorded, or the ones that shared an email
        # would each re-alert on their own next run.
        if not getattr(mailer, "dry_run", False):
            for job in alert.jobs:
                store.record_alert(job.id, today, urgent_kind(job))
        sent.append(alert)
    return sent
