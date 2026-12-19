"""Is every source still working? Answered in the digest, because nowhere else
is read.

Every partial failure in the ingest is caught so that one broken source cannot
cost the others: an IMAP login failure, an Adzuna 401, a parser that raises on
every message, a watchlist employer that stops answering. Each is printed, the
process exits 0, and under systemd the print goes to a journal nobody opens.
`OnFailure=` never fires, because nothing failed.

The digest's one health check did not help: it took max(last_seen) over ALL
listings, and Adzuna supplies four rows in five, so while Adzuna worked the
mailbox or the watchlist could be dead for months and the line stayed quiet.

So each LIVE fetch leaves a row per source in `source_runs`, and the digest
reads them. A replay leaves none: it says nothing about whether the source
still works, and recording it would reset the clock on a real outage.

Three things are reported, and only when wrong:

  * a source whose every fetch has failed for longer than the run cadence;
  * a mail source whose alerts arrive and parse to nothing -- the parser has
    rotted, which does not raise, it just quietly finds zero jobs;
  * the LinkedIn full-text pass (src/ingest/details.py) being refused, or
    finding no description in the pages, several runs in a row -- a footer
    note, since nothing is missed, the listings only go back to snippets;
  * a watchlist employer whose API answers and yields nothing, run after run.
    That is how ABB and Thales returned HTTP 200, no errors and no listings
    for five weeks (2026-09-19);
  * a mail source that has stopped receiving mail at all. A saved alert that
    expires, a board that closes, a Gmail filter that stops labelling: none
    of them fails a fetch or leaves an email to parse to nothing, so neither
    check above sees it. GradConnection sent its last listings on 9 Nov 2026
    and its shutdown notice on 27 Nov; every run in between reported it
    healthy. A footer note, since the silence may be a holiday break.

A mail source whose label is no longer configured is retired and not
reported at all -- its last runs would otherwise raise a stale alarm.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

#: `source` prefix for one watchlist employer, so its runs sit in the same
#: table as everything else without being mistaken for a top-level source.
EMPLOYER_PREFIX = "watchlist:"
#: `source` for the LinkedIn full-text pass (src/ingest/details.py). Not a
#: source of listings: when it fails nothing is missed, the listings just go
#: back to snippets. So it is a footer note and never a non-zero exit.
DETAILS_SOURCE = "details:linkedin"


@dataclass
class SourceRun:
    source: str
    ok: bool
    listings: int = 0
    messages: int = 0
    empty: int = 0
    error: str = ""


@dataclass
class Health:
    #: Shown first, in red: something is broken and listings are being missed.
    alarms: list[str] = field(default_factory=list)
    #: Shown in the footer: worth knowing, not worth a fright.
    notes: list[str] = field(default_factory=list)
    sources_ok: int = 0
    sources_seen: int = 0

    @property
    def healthy_line(self) -> str:
        if self.alarms or not self.sources_seen:
            return ""
        return f"all {self.sources_seen} sources fetched without error"


def runs_from_stats(*, fetch_stats=None, adzuna_listings=0, mail_stats=None,
                    mail_sources=(), watchlist_stats=None) -> list[SourceRun]:
    """One SourceRun per source that was fetched LIVE this run."""
    runs: list[SourceRun] = []

    if fetch_stats is not None and not fetch_stats.replayed:
        failed = bool(fetch_stats.errors) and adzuna_listings == 0
        runs.append(SourceRun(
            "adzuna", ok=not failed, listings=adzuna_listings,
            error="; ".join(fetch_stats.errors)[:300],
        ))

    if mail_stats is not None and not mail_stats.replayed:
        if not mail_stats.per_source and mail_stats.errors:
            # The login itself failed, so no folder was ever opened. Every
            # configured mail source is down, and each should say so.
            error = "; ".join(mail_stats.errors)[:300]
            runs.extend(SourceRun(s, ok=False, error=error) for s in mail_sources)
        for source, s in mail_stats.per_source.items():
            runs.append(SourceRun(
                source, ok=not s.error, listings=s.listings,
                messages=s.messages_seen, empty=s.empty_messages,
                error=s.error[:300],
            ))

    if watchlist_stats is not None and not watchlist_stats.replayed_from:
        employers = list(watchlist_stats.per_employer.values())
        if employers:
            runs.append(SourceRun(
                "watchlist", ok=any(e.ok for e in employers),
                listings=sum(getattr(e, "listings", 0) or 0 for e in employers),
                error="" if any(e.ok for e in employers)
                else "every employer check failed",
            ))
        for e in employers:
            # Only an employer whose API ANSWERED can have a meaningful zero.
            # A hash-mode employer always has zero listings, by construction.
            if e.ok and not e.api_responded:
                continue
            runs.append(SourceRun(
                EMPLOYER_PREFIX + e.slug, ok=e.ok,
                listings=getattr(e, "listings", 0) or 0, error=(e.error or "")[:300],
            ))
    return runs


def run_from_details(stats) -> SourceRun | None:
    """What the LinkedIn full-text pass did, if it asked LinkedIn anything.

    A replay, a run with nothing to read, or one served wholly from the cache
    says nothing about whether LinkedIn still answers, and records nothing.
    One description read off the network is a working pass, even if a 429
    cut it short: being rate-limited part-way is the designed behaviour.
    """
    if stats is None or stats.replay or not stats.requested:
        return None
    if stats.fetched_read:
        return SourceRun(DETAILS_SOURCE, ok=True, listings=stats.fetched_read,
                         messages=stats.requested)
    if stats.fetched:
        error = "pages came back with no description in them (layout changed?)"
    elif stats.refused:
        error = stats.refused
    elif stats.gone == stats.requested:
        return None                        # every listing had been taken down
    else:
        error = "no page could be fetched"
    return SourceRun(DETAILS_SOURCE, ok=False, messages=stats.requested,
                     error=error[:300])


def record(store, runs: list[SourceRun], when: datetime | None = None) -> int:
    when = when or datetime.now()
    for run in runs:
        store.record_source_run(when, run)
    return len(runs)


def is_critical(runs: list[SourceRun]) -> list[str]:
    """Failures worth a non-zero exit, so systemd's OnFailure mail fires.

    Deliberately narrow. One employer's careers page being down, or a Sheets
    503, happens most weeks and is reported in the digest; paging on it four
    times a week is how the failure mail gets filtered to a folder.
    """
    out = []
    for run in runs:
        if run.source.startswith(EMPLOYER_PREFIX) or run.ok:
            continue
        if run.source == DETAILS_SOURCE:
            continue
        out.append(f"{run.source}: {run.error or 'fetch failed'}")
    return out


def _streak(rows: list[dict], test) -> int:
    """How many of the most recent rows, newest first, satisfy `test`."""
    count = 0
    for row in rows:
        if not test(row):
            break
        count += 1
    return count


def report(store, config, *, today: date, since: date | None = None) -> Health:
    health = Health()
    try:
        rows = store.source_runs()
    except Exception:
        return health                      # a store from before this table
    if not rows:
        return health

    stale_after = int(config.get("digest.stale_after_days", 5))
    zero_warn = int(config.get("watchlist_check.zero_streak_warn", 6))
    error_warn = int(config.get("watchlist_check.error_streak_warn", 3))
    window_start = since or (today - timedelta(days=7))

    by_source: dict[str, list[dict]] = {}
    for row in rows:                       # newest first
        by_source.setdefault(row["source"], []).append(row)

    details_warn = int(config.get("details.linkedin.warn_after_runs", 3))
    silent_after = int(config.get("digest.mail_silent_after_days", 21))
    mail_sources = {
        (label or {}).get("source", "")
        for label in (config.get("gmail.labels", []) or [])
    }
    mail_sources.discard("")
    # Only a config that names its labels can retire one.
    retired = _mail_parsers() - mail_sources if mail_sources else set()

    for source, runs in sorted(by_source.items()):
        if source == DETAILS_SOURCE:
            failing = _streak(runs, lambda r: not r["ok"])
            if details_warn and failing >= details_warn:
                health.notes.append(
                    f"LinkedIn full text has not been read for {failing} runs "
                    f"({runs[0]['error'] or 'no detail'}) — LinkedIn listings "
                    f"are back to snippets, so expect \"year level not "
                    f"stated\" on them until it recovers"
                )
            continue
        if source in retired:
            continue
        employer = source.startswith(EMPLOYER_PREFIX)
        name = source[len(EMPLOYER_PREFIX):] if employer else source

        if employer:
            failing = _streak(runs, lambda r: not r["ok"])
            if failing >= error_warn:
                health.notes.append(
                    f"{name}: careers page has not answered for {failing} runs"
                )
                continue
            empty = _streak(runs, lambda r: r["ok"] and not r["listings"])
            if empty >= zero_warn:
                health.notes.append(
                    f"{name}: answered but listed nothing for {empty} runs — "
                    f"either no Australian student roles, or the search broke"
                )
            continue

        health.sources_seen += 1
        last_ok = next((r for r in runs if r["ok"]), None)
        newest = runs[0]
        if not newest["ok"]:
            down_since = last_ok["run_at"][:10] if last_ok else "the first run"
            days = (today - date.fromisoformat(newest["run_at"][:10])).days
            failing = _streak(runs, lambda r: not r["ok"])
            # One bad run is weather. Several, or one that is the only news
            # for days, is an outage.
            if failing >= 2 or days >= stale_after or last_ok is None:
                health.alarms.append(
                    f"{name}: the last {failing} fetch(es) failed "
                    f"(last worked: {down_since}) — {newest['error'] or 'no detail'}"
                )
                continue

        recent = [r for r in runs if r["run_at"][:10] > window_start.isoformat()]
        messages = sum(r["messages"] for r in recent)
        if messages and not sum(r["listings"] for r in recent):
            health.alarms.append(
                f"{name}: {messages} alert email(s) since {window_start:%d %b} "
                f"parsed to 0 listings — the parser has probably rotted"
            )
            continue
        if source in mail_sources and silent_after > 0:
            note = _silent_mailbox(name, runs, today, silent_after)
            if note:
                health.notes.append(note)
        health.sources_ok += 1
    return health


def _mail_parsers() -> set[str]:
    from src.parsers import known_sources
    return set(known_sources())


def _silent_mailbox(name: str, runs: list[dict], today: date,
                    silent_after: int) -> str:
    """A footer note when no mail has arrived for `silent_after` days.

    Measured from the newest run that read any message, or from the oldest
    run on record when none ever has -- so a store with a short history is
    not told a source is silent before it could know.
    """
    with_mail = next((r for r in runs if r["messages"]), None)
    since = date.fromisoformat((with_mail or runs[-1])["run_at"][:10])
    days = (today - since).days
    if days < silent_after:
        return ""
    when = f"since {since:%d %b}" if with_mail else f"in the {days} days on record"
    return (
        f"{name}: no alert email {when} — the saved alert may have expired "
        f"or been switched off, the board may have closed, or the Gmail "
        f"filter no longer labels it"
    )
