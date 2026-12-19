"""Console output.

Three blocks. The middle one is the actual deliverable of Phase 1: an honest
measurement of how much eligibility signal Adzuna carries. Expect it to be
overwhelmingly unknown/low -- Adzuna returns only a description snippet, so
the year-level language the classifier needs is almost never in the payload.
That number is what decides whether snippet-based classification is worth
keeping or whether eligibility has to wait for the GradConnection and Prosple
email sources in Phase 4.

The listing sections mirror docs/plan.md s9's digest structure so that Phase 7 is a
formatting change rather than a redesign.
"""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import asdict
from datetime import date

from src.models import Job
from src.store import VALID_STATUSES

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
GREY = "\033[90m"
RED = "\033[31m"

VERDICT_COLOUR = {
    "open": GREEN,
    "soft_penultimate": YELLOW,
    "unknown": BLUE,
    "final_year": GREY,
    "penultimate_only": GREY,
    "graduates_only": GREY,
}

SECTIONS = [
    ("open", "ELIGIBLE", "explicitly open to your year level"),
    ("soft_penultimate", "SOFT-GATED", "penultimate preferred but open — read these"),
    ("unknown", "UNKNOWN ELIGIBILITY", "not enough text to tell — worth a skim"),
]

FILED_AWAY = ["penultimate_only", "final_year", "graduates_only"]


def _colour_enabled() -> bool:
    return sys.stdout.isatty()


def _c(text: str, colour: str) -> str:
    return f"{colour}{text}{RESET}" if _colour_enabled() else text


def _width() -> int:
    return min(shutil.get_terminal_size((100, 24)).columns, 120)


def _rule(char: str = "-") -> str:
    return char * _width()


def _truncate(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def print_run_summary(fetch_stats, dedupe_stats, store_counts, elapsed: float) -> None:
    print()
    print(_c(_rule("="), BOLD))
    print(_c("  RUN SUMMARY", BOLD))
    print(_c(_rule("="), BOLD))

    if fetch_stats is None:
        print(f"  api calls         {_c('adzuna not run this pass', DIM)}")
    elif fetch_stats.replayed:
        print(f"  source            replay from data/raw/{fetch_stats.replayed_from} "
              f"({_c('0 API calls', GREEN)})")
    else:
        pct = (fetch_stats.calls_made / fetch_stats.call_budget * 100
               if fetch_stats.call_budget else 0)
        cap = _c(" [HIT CAP]", RED) if fetch_stats.hit_budget_cap else ""
        print(f"  api calls         {fetch_stats.calls_made}/{fetch_stats.call_budget}"
              f" ({pct:.0f}% of run budget){cap}"
              + (f", {fetch_stats.retries} retried after a 5xx"
                 if getattr(fetch_stats, "retries", 0) else ""))

    if fetch_stats is not None:
        print(f"  queries           {len(fetch_stats.queries_run)} run"
              + (f", {len(fetch_stats.queries_skipped)} skipped for budget"
                 if fetch_stats.queries_skipped else ""))
        print(f"  pages             {fetch_stats.pages_fetched}")
        print(f"  raw results       {fetch_stats.raw_results}")
    print(f"  intra-run dupes   {dedupe_stats.intra_run_collapsed} collapsed "
          f"({dedupe_stats.intra_run_exact} by id, "
          f"{dedupe_stats.intra_run_fuzzy} fuzzy)")
    print(f"  vs store          {_c(str(dedupe_stats.new) + ' new', BOLD)}, "
          f"{dedupe_stats.exact_matches} exact match, "
          f"{dedupe_stats.fuzzy_matches} fuzzy match")
    print(f"  store total       {store_counts} rows")
    print(f"  elapsed           {elapsed:.1f}s")

    if fetch_stats is None:
        return

    if fetch_stats.rate_limit_headers:
        print(f"  {_c('rate limit hdrs', BOLD)}   " + ", ".join(
            f"{k}={v}" for k, v in fetch_stats.rate_limit_headers.items()))
    else:
        print(f"  rate limit hdrs   {_c('none returned — quota still unmeasured', DIM)}")

    for err in fetch_stats.errors:
        print(f"  {_c('error', RED)}             {err}")


def print_mail_summary(stats) -> None:
    """Per-label mail ingest.

    The column that matters is `empty` -- messages that arrived and parsed to
    zero listings. Email templates are the part of this system guaranteed to
    break eventually (docs/plan.md s14), and when one does it does not raise: the
    parser just quietly finds nothing. A non-zero `empty` count against a
    label that used to produce listings is the early warning.
    """
    if not stats or (not stats.per_source and not stats.errors):
        return

    print()
    print(_c(_rule("="), BOLD))
    print(_c("  MAIL INGEST", BOLD))
    print(_c(_rule("="), BOLD))

    if stats.replayed:
        print(f"  source            replay from data/mail/{stats.replayed_from} "
              f"({_c('no mailbox connection', GREEN)})")
    elif stats.run_id:
        print(f"  cached to         data/mail/{stats.run_id}")

    if stats.per_source:
        print(f"  {'label':<22}{'msgs':>6}{'listings':>10}{'empty':>7}   uids")
        print(f"  {_rule('-')[:60]}")
    for _source, source_stats in sorted(stats.per_source.items()):
        empty = str(source_stats.empty_messages)
        if source_stats.empty_messages and not source_stats.listings:
            empty = _c(empty, RED)          # parser produced nothing at all
        elif source_stats.empty_messages:
            empty = _c(empty, YELLOW)
        print(f"  {_truncate(source_stats.folder, 22):<22}"
              f"{source_stats.messages_seen:>6}{source_stats.listings:>10}"
              f"{empty:>7}   {_c(source_stats.uid_range, DIM)}")
        if source_stats.error:
            print(f"    {_c('!', RED)} {source_stats.error}")

    if stats.skipped_sources:
        print(_c(f"  skipped (no parser yet): {', '.join(sorted(set(stats.skipped_sources)))}",
                 DIM))
    for err in stats.errors:
        print(f"  {_c('error', RED)}             {err}")

    if stats.messages_seen and not stats.listings:
        print()
        print(_c("  Mail arrived but nothing parsed out of it. Either the template "
                 "changed or the\n  label is catching something other than job "
                 "alerts. The raw .eml files are in\n  data/mail/ — diff one "
                 "against tests/fixtures/email/.", YELLOW))


def print_details_summary(stats, before: dict, state) -> None:
    """LinkedIn full-text pass (src/ingest/details.py): what it read, and
    which rows the classifiers changed their mind about once they could
    read the whole listing."""
    if not stats or not (stats.candidates or stats.refused):
        return
    how = "from cache (replay)" if stats.replay else f"{stats.fetched} fetched"
    print(f"  linkedin full text: {stats.read} of {stats.candidates} read ({how}, "
          f"{stats.from_cache} cached, {stats.gone} gone, {stats.unparsed} unparsed, "
          f"{stats.failed} failed, {stats.over_budget} left for next run)")
    if stats.refused:
        print(f"    stopped early: {stats.refused}")
    if stats.fetched + stats.from_cache and stats.unparsed == stats.fetched + stats.from_cache:
        print("    !! pages came back but no description was found in any: "
              "the page layout has probably changed")
    labels = ("year", "level", "relevance", "relocation")
    for job in stats.changed:
        was, now = before.get(job.id), state(job)
        if was and was != now:
            moved = ", ".join(f"{label} {a} -> {b}"
                              for label, a, b in zip(labels, was, now, strict=True)
                              if a != b)
            print(f"    {(job.company or '?')[:24]} — {job.title[:50]}: {moved}")


def print_watchlist_summary(stats) -> None:
    """Per-employer careers-page check (docs/plan.md s6).

    Two columns carry the signal and they are not the same question:

      `changed` -- the page moved. For a `hash` employer this IS the output.
      `listings` -- how many jobs came off it, and `full` how many arrived
        with a complete description. `full` is the number that matters: it is
        the only route in this whole project to an honest `open` eligibility
        verdict, because every other source ships a snippet.

    An employer sitting at 0/0 in `hash` mode is working as designed. One that
    used to extract listings and now reports 0 is the rot signal, the same way
    `empty` is for mail.
    """
    if not stats or (not stats.per_employer and not stats.errors
                     and not stats.skipped):
        return

    print()
    print(_c(_rule("="), BOLD))
    print(_c("  WATCHLIST", BOLD))
    print(_c(_rule("="), BOLD))

    if stats.replayed:
        print(f"  source            replay from data/watchlist/{stats.replayed_from} "
              f"({_c('no requests made', GREEN)})")
    elif stats.run_id:
        print(f"  cached to         data/watchlist/{stats.run_id}")

    if stats.per_employer:
        print(f"  {'employer':<20}{'mode':<9}{'changed':>9}{'listings':>10}{'full':>6}"
              f"   {'note'}")
        print(f"  {_rule('-')[:66]}")
    for employer_stats in sorted(stats.per_employer.values(), key=lambda s: s.name):
        if employer_stats.error:
            changed = _c("err", RED)
        elif employer_stats.first_seen:
            changed = _c("baseline", DIM)      # first sight, nothing to compare
        elif employer_stats.changed:
            changed = _c("YES", YELLOW)
        else:
            changed = _c("no", DIM)
        full = employer_stats.described
        note = employer_stats.ats or ""
        if employer_stats.dropped_offshore:
            note = f"{note}  −{employer_stats.dropped_offshore} offshore"
        print(f"  {_truncate(employer_stats.name, 20):<20}"
              f"{employer_stats.mode:<9}{changed:>9}"
              f"{employer_stats.listings:>10}{full:>6}   "
              f"{_c(note, DIM)}")
        if employer_stats.error:
            print(f"    {_c('!', RED)} {employer_stats.error}")

    if stats.skipped:
        print(_c(f"  not checked: {', '.join(stats.skipped)}", DIM))
    if getattr(stats, "rotting", None):
        # The streak, not the single failure. One error is a timeout; several
        # runs in a row is an employer that has silently dropped out, which is
        # what watchlist_state.consecutive_errors was recorded for.
        print(_c(f"  failing repeatedly: {', '.join(stats.rotting)}", YELLOW))
    if stats.hit_time_budget:
        print(_c("  hit the time budget — the rest keep their previous hash and "
                 "are picked up next run", YELLOW))


def print_sheet_summary(stats) -> None:
    if stats is None:
        return
    print()
    print(_c(_rule("="), BOLD))
    print(_c("  SHEET SYNC", BOLD)
          + (_c("   DRY RUN — nothing was written", YELLOW) if stats.dry_run else ""))
    print(_c(_rule("="), BOLD))

    if stats.header_written:
        print(f"  header            {_c('written / realigned', GREEN)}")
    print(f"  pulled            {stats.pulled} row(s) of your edits -> sqlite")
    for change in stats.changes[:20]:
        print(_c(f"      {change}", DIM))
    if len(stats.changes) > 20:
        print(_c(f"      … {len(stats.changes) - 20} more", DIM))
    print(f"  pushed            {stats.rows_updated} updated, "
          f"{stats.rows_appended} appended")

    if stats.invalid_statuses:
        print()
        print(_c(f"  {len(stats.invalid_statuses)} unrecognised status value(s) — "
                 f"left alone on BOTH sides:", YELLOW))
        for entry in stats.invalid_statuses[:10]:
            print(_c(f"      {entry}", YELLOW))
        print(_c(f"      valid: {', '.join(sorted(VALID_STATUSES))}", DIM))

    if stats.unknown_ids:
        print()
        print(_c(f"  {len(stats.unknown_ids)} sheet row(s) with an id the store does "
                 f"not know. Never deleted,\n  never written to — most likely rows "
                 f"merged away as duplicates.", DIM))

    for err in stats.errors:
        print(f"  {_c('error', RED)}             {err}")
    print()


def print_marks_summary(stats) -> None:
    """My mark emails (src/ingest/marks.py). Silent when there were none:
    most runs have none, and a heading over nothing is noise."""
    if stats is None or not (stats.messages_seen or stats.error):
        return
    print()
    print(_c(_rule("="), BOLD))
    print(_c("  MARKS FROM EMAIL", BOLD))
    print(_c(_rule("="), BOLD))
    if stats.replayed:
        print(f"  source            replay from data/marks/{stats.replayed_from}")
    else:
        print(f"  folder            {stats.folder}")
    print(f"  messages          {stats.messages_seen}, {stats.marks} mark(s), "
          f"{len(stats.applied)} written")
    for line in stats.applied[:30]:
        print(_c(f"      {line}", DIM))
    if stats.unknown:
        print(_c(f"  {len(stats.unknown)} id(s) matched nothing in the store: "
                 f"{', '.join(stats.unknown[:10])}", YELLOW))
    if stats.ambiguous:
        print(_c(f"  {len(stats.ambiguous)} id(s) matched more than one row: "
                 f"{', '.join(stats.ambiguous[:10])}", YELLOW))
    if stats.rejected_senders:
        print(_c(f"  {stats.rejected_senders} message(s) ignored: not from an "
                 f"allowed sender (marks.senders)", YELLOW))
    if stats.fetch_failures:
        print(_c(f"  {stats.fetch_failures} message(s) the server would not hand "
                 f"over; retried next run", YELLOW))
    if stats.error:
        print(f"  {_c('error', RED)}             {stats.error}")
    print()


def print_eligibility_diagnostics(jobs: list[Job]) -> None:
    """The Phase 1 deliverable: how much eligibility signal does Adzuna carry?"""
    print()
    print(_c(_rule("="), BOLD))
    print(_c("  ELIGIBILITY DIAGNOSTICS", BOLD)
          + _c("   (the actual Phase 1 measurement)", DIM))
    print(_c(_rule("="), BOLD))

    if not jobs:
        print("  nothing to classify")
        return

    total = len(jobs)
    confidences = ("high", "medium", "low")
    order = [v for v, _, _ in SECTIONS] + FILED_AWAY

    print(f"  {'verdict':<20}{'high':>7}{'medium':>8}{'low':>7}{'total':>8}{'':>4}share")
    print(f"  {_rule('-')[:60]}")
    for verdict in order:
        rows = [j for j in jobs if j.eligibility_verdict == verdict]
        if not rows:
            continue
        counts = [sum(1 for j in rows if j.eligibility_confidence == c)
                  for c in confidences]
        share = len(rows) / total * 100
        label = _c(f"{verdict:<20}", VERDICT_COLOUR.get(verdict, ""))
        print(f"  {label}{counts[0]:>7}{counts[1]:>8}{counts[2]:>7}"
              f"{len(rows):>8}{share:>8.0f}%")

    from collections import Counter

    from src.rolelevel import SURFACED_LEVELS

    levels = Counter(j.role_level for j in jobs)
    surfaced = sum(n for lvl, n in levels.items() if lvl in SURFACED_LEVELS)
    print()
    print(f"  {'role level':<20}{'count':>7}{'':>8}{'share':>8}")
    print(f"  {_rule('-')[:45]}")
    for lvl, n in levels.most_common():
        mark = _c(" surfaced", GREEN) if lvl in SURFACED_LEVELS else _c(" filed", GREY)
        print(f"  {lvl:<20}{n:>7}{'':>8}{n / total * 100:>7.0f}%{mark}")
    print(_c(f"  {total - surfaced}/{total} are not student-level roles at all "
             f"— kept in the sheet,\n  excluded from the digest. This is a "
             f"separate question from year eligibility.", DIM))

    unknown = sum(1 for j in jobs if j.eligibility_verdict == "unknown")
    snippet = sum(1 for j in jobs if not j.description_is_complete)
    print()
    print(f"  {unknown}/{total} ({unknown / total * 100:.0f}%) could not be classified.")
    if snippet:
        print(_c(f"  {snippet}/{total} descriptions were snippets rather than full "
                 f"text, which is\n  why. Adzuna does not return full descriptions; "
                 f"absence of year-level\n  language in a snippet is not evidence of "
                 f"eligibility.", DIM))
    else:
        # A watchlist-only run reaches here. Blaming snippets when every
        # description was complete would misread the one case where the
        # classifier had everything it needed and the ad still said nothing.
        print(_c("  Every description was complete, so this is not a data "
                 "problem: these\n  listings genuinely state no year level. "
                 "`unknown` is the honest answer.", DIM))


def print_listings(jobs: list[Job], *, limit: int | None = None) -> None:
    print()
    print(_c(_rule("="), BOLD))
    print(_c("  RANKED LISTINGS", BOLD))
    print(_c(_rule("="), BOLD))

    width = _width()
    for verdict, heading, blurb in SECTIONS:
        rows = sorted(
            (j for j in jobs if j.eligibility_verdict == verdict),
            key=lambda j: j.score, reverse=True,
        )
        if not rows:
            continue
        shown = rows[:limit] if limit else rows
        print()
        print(_c(f"  {heading}", VERDICT_COLOUR.get(verdict, "") + BOLD)
              + _c(f"  ({len(rows)}) — {blurb}", DIM))
        print(f"  {_rule('-')[:width - 2]}")
        for job in shown:
            _print_job(job, width)
        if len(rows) > len(shown):
            print(_c(f"    … {len(rows) - len(shown)} more", DIM))

    filed = [j for j in jobs if j.eligibility_verdict in FILED_AWAY]
    if filed:
        print()
        by_verdict = {
            v: sum(1 for j in filed if j.eligibility_verdict == v) for v in FILED_AWAY
        }
        detail = ", ".join(f"{n} {v}" for v, n in by_verdict.items() if n)
        print(_c(f"  FILED FOR 2028  ({len(filed)}) — {detail}", GREY))
        print(_c("  Kept in the store as the reconnaissance calendar (docs/plan.md s2.3), "
                 "excluded from the digest.", DIM))


def _print_job(job: Job, width: int) -> None:
    verdict_colour = VERDICT_COLOUR.get(job.eligibility_verdict, "")
    flag = f"{job.eligibility_verdict}/{job.eligibility_confidence}"
    status = "" if job.status == "new" else _c(f"  [{job.status}]", YELLOW)

    head = (f"  {_c(f'{job.score:5.1f}', BOLD)}  "
            f"{_truncate(job.company or '(no company)', 26):<26}  "
            f"{_truncate(job.title, width - 60)}")
    print(head + status)
    print(_c(f"         {_truncate(job.location or 'location unknown', 26):<26}  "
             f"{flag}", verdict_colour))
    if job.score_reason:
        print(_c(f"         {_truncate(job.score_reason, width - 12)}", DIM))
    if job.eligibility_evidence:
        print(_c(f"         evidence: {_truncate(job.eligibility_evidence, width - 22)}",
                 DIM))
    print(_c(f"         {job.url}", GREY))
    print()


def print_next_steps(jobs: list[Job]) -> None:
    print(_rule())
    surfaced = [j for j in jobs
                if j.eligibility_verdict in ("open", "soft_penultimate")]
    print(f"  {len(surfaced)} listings worth a look. "
          f"Spot-check a few against their real pages — the classifier's "
          f"`evidence`\n  field is what you are auditing.")
    print(_c("  Set a status:  python tools/mark.py <id> --status applied",
             DIM))
    print(_c("  Re-run free:   python run_ingest.py --replay --replay-mail "
             "--replay-watchlist", DIM))
    print()


def emit_json(jobs: list[Job], fetch_stats, dedupe_stats, mail_stats=None,
              watchlist_stats=None) -> None:
    payload = {
        "generated": date.today().isoformat(),
        "fetch": asdict(fetch_stats) if fetch_stats else None,
        "mail": asdict(mail_stats) if mail_stats else None,
        "watchlist": asdict(watchlist_stats) if watchlist_stats else None,
        "dedupe": asdict(dedupe_stats),
        "jobs": [
            {
                "id": j.id, "score": j.score, "company": j.company, "title": j.title,
                "location": j.location, "location_bucket": j.location_bucket,
                "company_norm": j.company_norm, "title_norm": j.title_norm,
                "verdict": j.eligibility_verdict,
                "confidence": j.eligibility_confidence,
                "evidence": j.eligibility_evidence,
                "description_is_complete": j.description_is_complete,
                "score_reason": j.score_reason,
                "source": j.source,
                "source_ids": j.source_ids, "all_sources": j.all_sources,
                "closing_date": j.closing_date, "status": j.status, "url": j.url,
            }
            for j in sorted(jobs, key=lambda j: j.score, reverse=True)
        ],
    }
    print(json.dumps(payload, indent=2, default=str))


def print_reclassification(result) -> None:
    """What a rule change did to rows already in the store.

    This is the measurement a classifier change is judged on, so it prints
    every listing whose surfaced state flipped, not a sample: run against a
    copy of the store (--db) and read them.
    """
    print(f"  reclassified {result.rows} stored rows under changed rules: "
          f"{result.changed} changed, surfaced "
          f"{result.surfaced_before} -> {result.surfaced_after}")
    for (column, old, new), count in sorted(
        result.transitions.items(), key=lambda kv: (kv[0][0], -kv[1])
    ):
        print(f"    {column:<20} {old:>16} -> {new:<16} {count:>5}")
    gained = [f for f in result.flips if f[2] == "gained"]
    lost = [f for f in result.flips if f[2] == "lost"]
    for label, flips in (("now surfaced", gained), ("no longer surfaced", lost)):
        if not flips:
            continue
        limit = 40
        print(f"    {label} ({len(flips)}):")
        for title, company, _ in sorted(flips)[:limit]:
            print(f"      {(company or '?')[:28]:<28} {title[:70]}")
        if len(flips) > limit:
            print(f"      … and {len(flips) - limit} more")
