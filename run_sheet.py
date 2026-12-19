#!/usr/bin/env python3
"""Sync SQLite <-> the Google Sheet (docs/plan.md s7, Phase 3).

    python run_sheet.py --dry-run     # print the diff, touch nothing
    python run_sheet.py               # pull user edits, then push computed columns
    python run_sheet.py --pull-only   # phone edits -> SQLite
    python run_sheet.py --push-only   # SQLite -> sheet

SQLite is the source of truth. The sheet is a projection of it, except for
`status`, `applied_date` and `notes`, which are yours and only ever travel
sheet -> SQLite.

Run --dry-run first on a sheet with real data in it.
"""

from __future__ import annotations

import argparse
import sys

from src.config import MissingSecret, load_config
from src.report import print_sheet_summary
from src.sheet import (
    HEADERS,
    SheetSync,
    TOP_HEADERS,
    TopView,
    open_named,
    open_spreadsheet,
)
from src.score import Scorer, rescore_store
from src.store import Store


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Sync the Google Sheet.")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="report what would change; makes no write")
    p.add_argument("--pull-only", action="store_true", dest="pull_only",
                   help="read your edits into SQLite, write nothing back")
    p.add_argument("--push-only", action="store_true", dest="push_only",
                   help="write computed columns out, ignore your edits "
                        "(dangerous: a phone edit made since the last pull is "
                        "overwritten)")
    p.add_argument("--db", default=None, help="override the SQLite path")
    return p.parse_args(argv)


def _write_top(spreadsheet, store, config, dry_run):
    """Rebuild the ranked tab. Never fails the sync that already succeeded."""
    title = config.get("sheets.top_worksheet", "top")
    if not title:
        return None
    try:
        worksheet = open_named(spreadsheet, title, cols=len(TOP_HEADERS))
        view = TopView(worksheet, store, config, dry_run=dry_run)
        return view.write()
    except Exception as exc:
        print(f"\nranked tab failed (the sync itself is fine): {exc}\n",
              file=sys.stderr)
    return None


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.pull_only and args.push_only:
        print("--pull-only and --push-only are mutually exclusive", file=sys.stderr)
        return 2

    config = load_config()
    try:
        spreadsheet = open_spreadsheet(config)
        worksheet = open_named(
            spreadsheet, config.get("sheets.worksheet", "jobs"), cols=len(HEADERS)
        )
    except MissingSecret as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"\ncould not open the sheet: {exc}\n"
              "  * is SHEET_ID the long id from the sheet's URL?\n"
              "  * has the service account in service-account.json been added "
              "to the sheet as an Editor?\n", file=sys.stderr)
        return 2

    store = Store(args.db) if args.db else Store()
    try:
        # Scores depend on today's date; see score.rescore_store.
        rescore_store(store, Scorer(config))
        sync = SheetSync(worksheet, store, dry_run=args.dry_run)
        if args.pull_only:
            sync.pull()
        elif args.push_only:
            sync.push()
        else:
            sync.sync()
        print_sheet_summary(sync.stats)

        # After the push, never before: the ranked tab is built from what
        # SQLite holds once this cycle's phone edits have been pulled in, so a
        # listing marked `not_interested` on the phone drops off it the same
        # run rather than the next one.
        if not args.pull_only:
            top = _write_top(spreadsheet, store, config, args.dry_run)
            if top is not None:
                print(f"  ranked tab       {top.rows_updated} row(s) -> "
                      f"`{config.get('sheets.top_worksheet', 'top')}`"
                      + ("  (dry run)" if args.dry_run else ""))
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
