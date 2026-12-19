#!/usr/bin/env python3
"""Ingest entrypoint: Adzuna + Gmail alert mail + careers pages -> SQLite,
then his email marks, urgent alerts, follow-up reminders and the sheet sync.

    python run_ingest.py                      # live fetch, every source
    python run_ingest.py --sources adzuna     # one source only
    python run_ingest.py --replay             # cached Adzuna JSON, zero API calls
    python run_ingest.py --replay-mail        # cached .eml, no mailbox connection
    python run_ingest.py --replay-watchlist   # cached careers pages, zero requests
    python run_ingest.py --no-sheet --no-email   # store only: no sheet, no mail
    python run_ingest.py --db copy.db         # against a scratch copy of the store
    python run_ingest.py --limit 10           # cap listings shown per section
    python run_ingest.py --json               # machine-readable, for eyeballing dedup

The order of the steps in main() is load-bearing; CLAUDE.md "The pipeline"
says why. The weekly digest is a separate entrypoint (run_digest.py) so a
broken ingest cannot take it down.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date

from src.config import MissingSecret, ensure_data_dirs, load_config
from src.dedupe import (
    DEFAULT_ROUND_GAP_DAYS,
    DEFAULT_ROUND_GAP_DAYS_DATED,
    find_duplicate_pairs,
    reconcile,
)
from src import health
from src.ingest import adzuna, gmail
from src.ingest import details
from src.ingest import marks as marks_ingest
from src.ingest import watchlist as watchlist_ingest
from src.normalise import NORM_VERSION
from src.relevance import RelevanceClassifier
from src.relocation import RelocationClassifier
from src.rolelevel import RoleLevelClassifier
from src.report import (
    emit_json,
    print_eligibility_diagnostics,
    print_listings,
    print_mail_summary,
    print_details_summary,
    print_marks_summary,
    print_next_steps,
    print_reclassification,
    print_run_summary,
    print_sheet_summary,
    print_watchlist_summary,
)
from src.reclassify import Classifiers, reclassify_if_stale
from src.score import Scorer, apply_scores, rescore_store
from src.store import Store

MAIL_SOURCES = "gradconnection prosple seek indeed linkedin macquarie glassdoor".split()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Fetch, classify and rank internships.")
    p.add_argument("--replay", action="store_true",
                   help="re-run Adzuna from the newest cached responses; makes no "
                        "API calls")
    p.add_argument("--replay-mail", action="store_true", dest="replay_mail",
                   help="re-parse the newest cached .eml files; makes no mailbox "
                        "connection")
    p.add_argument("--sources", default=None,
                   help="comma-separated subset, e.g. adzuna,gradconnection "
                        "(default: everything configured)")
    p.add_argument("--limit", type=int, default=None,
                   help="max listings to print per section")
    p.add_argument("--json", action="store_true", dest="as_json",
                   help="emit machine-readable JSON instead of the console report")
    p.add_argument("--replay-watchlist", action="store_true", dest="replay_watchlist",
                   help="re-parse the newest cached careers pages; makes no "
                        "requests")
    p.add_argument("--no-watchlist", action="store_true", dest="no_watchlist",
                   help="skip the employer careers-page check")
    p.add_argument("--no-sheet", action="store_true", dest="no_sheet",
                   help="skip the Google Sheet sync at the end of the run")
    p.add_argument("--no-email", action="store_true", dest="no_email",
                   help="skip urgent alerts entirely")
    p.add_argument("--dry-run-email", action="store_true", dest="dry_run_email",
                   help="print urgent alerts instead of sending them")
    p.add_argument("--reclassify", action="store_true",
                   help="re-run the classifiers over every stored row even if "
                        "the rules have not changed")
    p.add_argument("--db", default=None, help="override the SQLite path")
    return p.parse_args(argv)


def _requested(args) -> set[str] | None:
    if not args.sources:
        return None
    return {s.strip() for s in args.sources.split(",") if s.strip()}


def _best_effort(what: str, step, default=None):
    """Run one step that talks to something outside the store, and never let
    it fail the run.

    Every step below comes after the fetch: by then the ingest has spent
    Adzuna quota and (mostly) written to SQLite, and an SMTP outage, a Sheets
    503 or a careers page behind a new bot wall must not cost that. So the
    failure is printed and the run carries on -- the next run retries, since
    none of these steps records success before it has succeeded. What the
    reader needs to know about a source that stays down reaches him through
    src/health.py and the digest, not through this message.
    """
    try:
        return step()
    except MissingSecret as exc:
        print(f"\nskipping {what}: {exc}\n", file=sys.stderr)
    except Exception as exc:
        print(f"\n{what} failed (the run itself is fine): {exc}\n", file=sys.stderr)
    return default


def _mailer(config, args):
    from src.notify import DryRunMailer, Mailer

    return DryRunMailer() if args.dry_run_email else Mailer(config)


def _fire_urgent(config, store, args):
    """Send urgent alerts for anything closing inside the window.

    Fires from ingest rather than on a schedule (PLAN.md s4): a deadline four
    days out cannot wait for Saturday.

    Scans the WHOLE store, not just this run's listings. s9 says "if a newly
    -found listing ... closes within 5 days", but a listing does not have to
    be new to become urgent -- one first seen three weeks ago crosses into
    the window purely because time passed, and would never be looked at
    again. The alerts_sent table is what stops repeats, so widening the scan
    costs nothing and closes that gap.
    """
    if args.no_email:
        return []

    def step():
        from src.digest import send_urgent

        mailer = _mailer(config, args)
        sent = send_urgent(store, store.all_jobs(), config, mailer)
        if sent and not args.dry_run_email:
            # Both numbers, because they differ: one employer's twelve
            # disciplines are one email. Reporting only the listing count
            # would suggest a flood that was not sent, and reporting only the
            # email count would hide how much ground it covered.
            listings = sum(len(a.jobs) for a in sent)
            covers = "" if listings == len(sent) else f" covering {listings} listing(s)"
            print(f"\n  sent {len(sent)} urgent alert(s){covers} to {mailer.to}")
        return sent

    return _best_effort("urgent alerts", step, [])


def _fire_fresh(config, store, args):
    """Email what this run found that is new (digest.build_fresh).

    After the marks, so nothing he has answered is offered, and after the
    urgent alerts. The Saturday digest is still the full picture; this is
    what stops a Monday listing waiting for it.
    """
    if args.no_email:
        return None

    def step():
        from src.digest import send_fresh

        mailer = _mailer(config, args)
        sent = send_fresh(store, config, mailer)
        if sent and not args.dry_run_email:
            print(f"\n  sent {len(sent.rendered_ids)} new listing(s) to {mailer.to}")
        return sent

    return _best_effort("the new-listings email", step)


def _fire_followups(config, store, args):
    """Remind him to follow up on applications whose time has come.

    After the marks (an `applied` sent this week starts its clock; an
    `interviewing` or `rejected` stops it) and after the urgent alerts (a
    deadline matters more than a nudge).
    """
    if args.no_email:
        return []

    def step():
        from src import followup
        from src.digest import mark_address

        sent = followup.send(store, store.all_jobs(), config, _mailer(config, args),
                             mark_to=mark_address())
        if sent and not args.dry_run_email:
            print(f"\n  sent a follow-up reminder covering {len(sent)} application(s)")
        return sent

    return _best_effort("follow-up reminders", step, [])


def _gate_state(job) -> tuple[str, str, str, str]:
    """What the classifiers say about a row, to show what full text changed."""
    return (job.eligibility_verdict, job.role_level, job.relevance,
            job.relocation_support)


def _apply_marks(config, store, args, requested):
    """Read his applied / later / not yet / skip emails and write the statuses.

    After the store is up to date and BEFORE the urgent alerts and the sheet:
    an `applied` sent on Tuesday must silence Wednesday's urgent alert for
    that deadline, and the sheet push should carry the new status out.

    If it fails the watermark has not moved, so the marks are simply read
    next time.
    """
    if requested is not None and "marks" not in requested:
        return None
    return _best_effort(
        "reading marks",
        lambda: marks_ingest.fetch(config, store, replay=args.replay_mail),
    )


def _check_watchlist(config, store, args, requested):
    """Check the employer careers pages (PLAN.md s6, Phase 9).

    Twenty HTTP requests to sites nobody here controls. If the pass fails
    every employer keeps its previous hash, so the next run simply picks it
    up. Returns (stats, jobs).
    """
    if args.no_watchlist or not config.get("watchlist_check.enabled", True):
        return None, []
    if requested is not None and "watchlist" not in requested:
        return None, []

    def step():
        jobs, stats = watchlist_ingest.fetch(
            config, store, replay=args.replay_watchlist
        )
        return stats, jobs

    return _best_effort("the watchlist check", step, (None, []))


def _sync_sheet(config, store, args):
    """Push the run's results to the Google Sheet, if it is configured.

    The sheet is a projection, and a projection can be rebuilt on the next
    run.
    """
    if args.no_sheet or not config.get("sheets.enabled", False):
        return None

    def step():
        from src.sheet import (
            HEADERS, TOP_HEADERS, SheetSync, TopView, open_named, open_spreadsheet,
        )
        spreadsheet = open_spreadsheet(config)
        worksheet = open_named(
            spreadsheet, config.get("sheets.worksheet", "jobs"), cols=len(HEADERS)
        )
        stats = SheetSync(worksheet, store).sync()
        # After sync(), so the ranked tab reflects this cycle's phone edits.
        title = config.get("sheets.top_worksheet", "top")
        if title:
            TopView(
                open_named(spreadsheet, title, cols=len(TOP_HEADERS)),
                store, config,
            ).write()
        return stats

    return _best_effort("the sheet sync", step)


def main(argv=None) -> int:
    args = parse_args(argv)
    started = time.monotonic()

    config = load_config()
    ensure_data_dirs()
    requested = _requested(args)

    # The store is opened first: gmail ingest reads its per-folder UID
    # watermark from it, so a re-run does not re-download the mailbox.
    store = Store(args.db) if args.db else Store()
    try:
        jobs = []
        adzuna_jobs = []
        fetch_stats = mail_stats = watchlist_stats = None

        if requested is None or "adzuna" in requested:
            try:
                adzuna_jobs, fetch_stats = adzuna.fetch(config, replay=args.replay)
                jobs.extend(adzuna_jobs)
            except MissingSecret as exc:
                print(f"\n{exc}\n", file=sys.stderr)
                return 2

        mail_sources = None if requested is None else requested & set(MAIL_SOURCES)
        if mail_sources is None or mail_sources:
            try:
                mail_jobs, mail_stats = gmail.fetch(
                    config, store,
                    replay=args.replay_mail,
                    sources=mail_sources,
                )
                jobs.extend(mail_jobs)
            except MissingSecret as exc:
                # Adzuna results are already in hand; losing them because the
                # mailbox is not configured yet would waste the API calls.
                print(f"\nskipping mail ingest: {exc}\n", file=sys.stderr)

        # Careers pages last of the three sources: they are the slowest and the
        # least reliable, and everything already fetched is in hand by now.
        watchlist_stats, watchlist_jobs = _check_watchlist(
            config, store, args, requested
        )
        jobs.extend(watchlist_jobs)

        # What each source did this run, for the digest to report on. Live
        # fetches only: a replay says nothing about whether a source works.
        source_runs = health.runs_from_stats(
            fetch_stats=fetch_stats, adzuna_listings=len(adzuna_jobs),
            mail_stats=mail_stats,
            mail_sources=[e["source"] for e in gmail.configured_labels(config, mail_sources)],
            watchlist_stats=watchlist_stats,
        )
        health.record(store, source_runs)

        # Bring any rows written by an older normalisation up to date first, so
        # matching compares like with like. Ids are preserved, so nothing the
        # user typed is orphaned.
        threshold = float(config.get("dedupe.title_similarity", 0.85))
        recleaned = store.reclean_urls()
        if recleaned and not args.as_json:
            print(f"  recleaned {recleaned} stored urls")
        retitled = store.reclean_titles()
        if retitled and not args.as_json:
            print(f"  cut {retitled} stored titles back to their first line")
        backfilled = store.backfill_role_levels(RoleLevelClassifier(config))
        if backfilled:
            print(f"  classified role level for {backfilled} existing rows")
        backfilled = store.backfill_relevance(RelevanceClassifier(config))
        if backfilled:
            print(f"  classified relevance for {backfilled} existing rows")
        backfilled = store.backfill_relocation(RelocationClassifier(config))
        if backfilled:
            print(f"  classified relocation support for {backfilled} existing rows")
        migrated = store.migrate_norms(NORM_VERSION)
        if migrated or retitled:
            if migrated:
                print(f"  migrated {migrated} rows to normalisation v{NORM_VERSION}")
            # Better normalisation can reveal that two stored rows were always
            # the same job. Merge them oldest-id-wins so the user's status and
            # notes follow the surviving row.
            pairs = find_duplicate_pairs(store.all_jobs(), threshold)
            for keep, drop in pairs:
                store.merge(keep, drop)
            if pairs:
                print(f"  merged {len(pairs)} newly-detected duplicate rows")

        # Rows already stored were classified under whatever rules were
        # current when an ingest last touched them. When the rules or their
        # config have changed since, re-run them over everything -- BEFORE
        # reconcile, so `existing` is read after the change.
        reclassified = reclassify_if_stale(store, config, force=args.reclassify)
        if reclassified is not None and not args.as_json:
            print_reclassification(reclassified)

        existing = store.all_jobs()
        result = reconcile(
            jobs, existing, threshold=threshold,
            round_gap_days=int(config.get(
                "dedupe.new_round_gap_days", DEFAULT_ROUND_GAP_DAYS)),
            round_gap_days_dated=int(config.get(
                "dedupe.new_round_gap_days_dated", DEFAULT_ROUND_GAP_DAYS_DATED)),
            run_dates=store.ingest_dates(),
        )

        touched = result.to_insert + result.to_update
        classifiers = Classifiers.from_config(config)
        for job in touched:
            classifiers.apply(job)

        # The full text of the LinkedIn listings that pass the gates, then
        # the classifiers again over the rows it replaced the snippet on:
        # a year requirement, or relocation support, is only ever in the
        # full text. After the first pass because the gates decide what is
        # worth a request. See src/ingest/details.py.
        detail_stats = details.enrich(touched, config, store,
                                      replay=args.replay_mail)
        # Recorded for the digest: it is the only place he would learn that
        # LinkedIn has stopped answering (src/health.py).
        if (details_run := health.run_from_details(detail_stats)) is not None:
            health.record(store, [details_run])
        before = {j.id: _gate_state(j) for j in detail_stats.changed}
        for job in detail_stats.changed:
            classifiers.apply(job)
        if not args.as_json:
            print_details_summary(detail_stats, before, _gate_state)

        scorer = Scorer(config)
        apply_scores(touched, scorer)

        existing_ids = {j.id for j in existing}
        store.upsert_many(touched, existing_ids)

        # Then everything else. Scoring only `touched` froze closing_urgency
        # at whatever "today" was when a row was last matched; see
        # score.rescore_store for what that did to the ranking.
        rescored = rescore_store(store, scorer)
        if rescored and not args.as_json:
            print(f"  rescored {rescored} stored rows against today's date")

        # Only now are the fetched messages truly handled, so only now do the
        # mailbox watermarks move. Committed earlier, a parser raising between
        # fetch and this line lost the listings while the watermark said they
        # had been dealt with, and IMAP never offered them again.
        if mail_stats is not None:
            gmail.commit_state(store, mail_stats, date.today())

        # His marks first: a listing he applied to this week must not be
        # alerted on or pushed to the sheet as still open.
        marks_stats = _apply_marks(config, store, args, requested)

        # Before the sheet: a deadline four days out matters more than a
        # spreadsheet refresh, and the sheet is the more likely to fail.
        _fire_urgent(config, store, args)
        _fire_fresh(config, store, args)
        _fire_followups(config, store, args)
        sheet_stats = _sync_sheet(config, store, args)

        # Everything a working source found is stored and alerted on by now,
        # so this costs nothing -- but a source that is DOWN has to fail the
        # unit, or systemd's OnFailure mail can never fire: every one of these
        # is caught above precisely so the run can finish, and used to exit 0.
        critical = health.is_critical(source_runs)

        if args.as_json:
            emit_json(touched, fetch_stats, result.stats, mail_stats,
                      watchlist_stats)
            return 1 if critical else 0

        elapsed = time.monotonic() - started
        print_run_summary(fetch_stats, result.stats, store.count(), elapsed)
        print_mail_summary(mail_stats)
        print_marks_summary(marks_stats)
        print_watchlist_summary(watchlist_stats)
        print_sheet_summary(sheet_stats)
        print_eligibility_diagnostics(touched)
        print_listings(touched, limit=args.limit)
        print_next_steps(touched)
        if critical:
            print("\nSOURCE DOWN — the run finished, but exits non-zero so the "
                  "failure mail fires:", file=sys.stderr)
            for line in critical:
                print(f"  {line}", file=sys.stderr)
            return 1
        return 0
    finally:
        store.conn.commit()
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
