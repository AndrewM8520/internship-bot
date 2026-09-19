#!/usr/bin/env python3
"""Ingest entrypoint: Adzuna + Gmail alert mail -> SQLite -> console.

    python run_ingest.py                      # live fetch, every source
    python run_ingest.py --sources adzuna     # one source only
    python run_ingest.py --replay             # cached Adzuna JSON, zero API calls
    python run_ingest.py --replay-mail        # cached .eml, no mailbox connection
    python run_ingest.py --limit 10           # cap listings shown per section
    python run_ingest.py --json               # machine-readable, for eyeballing dedup

No Google Sheet and no email digest yet -- those are Phases 3 and 7. See
PLAN.md s11.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date

from src.config import MissingSecret, ensure_data_dirs, load_config
from src.dedupe import find_duplicate_pairs, reconcile
from src.eligibility import EligibilityClassifier, classify_job
from src.ingest import adzuna, gmail
from src.ingest import watchlist as watchlist_ingest
from src.normalise import NORM_VERSION
from src.relevance import RelevanceClassifier
from src.relevance import classify_job as classify_relevance
from src.relocation import RelocationClassifier
from src.relocation import classify_job as classify_relocation
from src.rolelevel import RoleLevelClassifier
from src.rolelevel import classify_job as classify_role
from src.report import (
    emit_json,
    print_eligibility_diagnostics,
    print_listings,
    print_mail_summary,
    print_next_steps,
    print_run_summary,
    print_sheet_summary,
    print_watchlist_summary,
)
from src.score import Scorer, apply_scores, rescore_store
from src.store import Store

MAIL_SOURCES = "gradconnection prosple seek indeed linkedin".split()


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
    p.add_argument("--db", default=None, help="override the SQLite path")
    return p.parse_args(argv)


def _requested(args) -> set[str] | None:
    if not args.sources:
        return None
    return {s.strip() for s in args.sources.split(",") if s.strip()}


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

    Failures are swallowed and reported: the ingest has already written to
    SQLite and spent API quota, and an SMTP outage must not cost that.
    """
    if args.no_email:
        return []
    try:
        from src.digest import send_urgent
        from src.notify import DryRunMailer, Mailer

        mailer = DryRunMailer() if args.dry_run_email else Mailer(config)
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
    except MissingSecret as exc:
        print(f"\nskipping urgent alerts: {exc}\n", file=sys.stderr)
    except Exception as exc:
        print(f"\nurgent alert failed (the run itself is fine): {exc}\n",
              file=sys.stderr)
    return []


def _check_watchlist(config, store, args, requested):
    """Check the employer careers pages (PLAN.md s6, Phase 9).

    Failures are swallowed and reported, for the same reason the sheet sync
    and the urgent alerts are. This is twenty HTTP requests to sites nobody
    here controls; one of them being down, slow or newly behind a bot wall
    must not cost a run that has already spent Adzuna quota. Every employer
    keeps its previous hash, so the next run simply picks it up.
    """
    if args.no_watchlist or not config.get("watchlist_check.enabled", True):
        return None, []
    if requested is not None and "watchlist" not in requested:
        return None, []
    try:
        jobs, stats = watchlist_ingest.fetch(
            config, store, replay=args.replay_watchlist
        )
        return stats, jobs
    except Exception as exc:
        print(f"\nwatchlist check failed (the run itself is fine): {exc}\n",
              file=sys.stderr)
    return None, []


def _sync_sheet(config, store, args):
    """Push the run's results to the Google Sheet, if it is configured.

    Every failure here is swallowed and reported. A sheet that is misconfigured,
    rate-limited or simply unreachable must never fail the ingest that has
    already spent API quota and already written to SQLite -- the sheet is a
    projection, and a projection can be rebuilt on the next run.
    """
    if args.no_sheet or not config.get("sheets.enabled", False):
        return None
    try:
        from src.sheet import (
            HEADERS, TOP_HEADERS, SheetSync, TopView, open_named, open_spreadsheet,
        )
        spreadsheet = open_spreadsheet(config)
        worksheet = open_named(
            spreadsheet, config.get("sheets.worksheet", "jobs"), cols=len(HEADERS)
        )
        sync = SheetSync(worksheet, store)
        stats = sync.sync()
        # After sync(), so the ranked tab reflects this cycle's phone edits.
        title = config.get("sheets.top_worksheet", "top")
        if title:
            TopView(
                open_named(spreadsheet, title, cols=len(TOP_HEADERS)),
                store, config,
            ).write()
        return stats
    except MissingSecret as exc:
        print(f"\nskipping sheet sync: {exc}\n", file=sys.stderr)
    except Exception as exc:
        print(f"\nsheet sync failed (the run itself is fine): {exc}\n", file=sys.stderr)
    return None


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

        # Bring any rows written by an older normalisation up to date first, so
        # matching compares like with like. Ids are preserved, so nothing the
        # user typed is orphaned.
        threshold = float(config.get("dedupe.title_similarity", 0.85))
        recleaned = store.reclean_urls()
        if recleaned:
            print(f"  recleaned {recleaned} stored urls")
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

        existing = store.all_jobs()
        result = reconcile(jobs, existing, threshold=threshold)

        touched = result.to_insert + result.to_update
        classifier = EligibilityClassifier(config)
        roles = RoleLevelClassifier(config)
        relevance = RelevanceClassifier(config)
        relocation = RelocationClassifier(config)
        for job in touched:
            verdict = classify_job(job, classifier)
            job.eligibility_verdict = verdict.verdict
            job.eligibility_confidence = verdict.confidence
            job.eligibility_evidence = verdict.evidence
            # Separate question from the year level: is this a student role
            # at all? See src/rolelevel.py.
            role = classify_role(job, roles)
            job.role_level = role.level
            job.role_level_evidence = role.evidence
            # Third gate: is it engineering? See src/relevance.py.
            rel = classify_relevance(job, relevance)
            job.relevance = rel.level
            job.relevance_evidence = rel.evidence
            # Not a gate: nothing is filtered on this. It only tells scoring
            # whether an out-of-Sydney role is affordable. See src/score.py.
            move = classify_relocation(job, relocation)
            job.relocation_support = move.level
            job.relocation_evidence = move.evidence

        scorer = Scorer(config)
        apply_scores(touched, scorer)

        existing_ids = {j.id for j in existing}
        store.upsert_many(touched, existing_ids)

        # Then everything else. Scoring only `touched` froze closing_urgency
        # at whatever "today" was when a row was last matched; see
        # score.rescore_store for what that did to the ranking.
        rescored = rescore_store(store, scorer)
        if rescored:
            print(f"  rescored {rescored} stored rows against today's date")

        # Only now are the fetched messages truly handled, so only now do the
        # mailbox watermarks move. Committed earlier, a parser raising between
        # fetch and this line lost the listings while the watermark said they
        # had been dealt with, and IMAP never offered them again.
        if mail_stats is not None:
            gmail.commit_state(store, mail_stats, date.today())

        # Before the sheet: a deadline four days out matters more than a
        # spreadsheet refresh, and the sheet is the more likely to fail.
        _fire_urgent(config, store, args)
        sheet_stats = _sync_sheet(config, store, args)

        if args.as_json:
            emit_json(touched, fetch_stats, result.stats, mail_stats,
                      watchlist_stats)
            return 0

        elapsed = time.monotonic() - started
        print_run_summary(fetch_stats, result.stats, store.count(), elapsed)
        print_mail_summary(mail_stats)
        print_watchlist_summary(watchlist_stats)
        print_sheet_summary(sheet_stats)
        print_eligibility_diagnostics(touched)
        print_listings(touched, limit=args.limit)
        print_next_steps(touched)
        return 0
    finally:
        store.conn.commit()
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
