#!/usr/bin/env python3
"""Weekly digest (PLAN.md s9). Saturday 9:00 AM, so it can be acted on Sunday.

    python run_digest.py --dry-run     # print it, send nothing
    python run_digest.py               # send, and record the watermark
    python run_digest.py --since 2026-08-01
    python run_digest.py --no-watermark

Separate from run_ingest.py on purpose (PLAN.md s4): a broken ingest must not
silently take the digest down with it, and vice versa. They are separate
systemd units for the same reason.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date

from src.config import MissingSecret, load_config
from src.digest import as_message, build, record_shown, render_text
from src.notify import DryRunMailer, Mailer
from src.score import Scorer, rescore_store
from src.store import Store


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Send the weekly digest.")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="print the digest instead of sending it")
    p.add_argument("--since", default=None,
                   help="treat listings first seen after this date as new "
                        "(YYYY-MM-DD); default is the last digest")
    p.add_argument("--no-watermark", action="store_true", dest="no_watermark",
                   help="do not record this run, so the next digest covers the "
                        "same window again")
    p.add_argument("--db", default=None)
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    config = load_config()
    today = date.today()

    since = None
    if args.since:
        try:
            since = date.fromisoformat(args.since)
        except ValueError:
            print(f"--since must be YYYY-MM-DD, got {args.since!r}", file=sys.stderr)
            return 2

    store = Store(args.db) if args.db else Store()
    try:
        # A score is a function of the listing AND the date, so it is brought
        # up to today here rather than trusted from the last ingest. If the
        # ingest is broken, the digest still must not rank on a week-old
        # "closes in 3d".
        rescore_store(store, Scorer(config, today=today))
        digest = build(store, config, today=today, since=since)

        if args.dry_run:
            print(render_text(digest))
            print(f"\n(dry run — subject would be: {digest.subject})")
            return 0

        try:
            mailer = Mailer(config)
        except MissingSecret as exc:
            print(f"\n{exc}\n", file=sys.stderr)
            return 2

        sent = False
        if digest.is_empty and not config.get("digest.send_when_empty", False):
            # An empty digest every week is how a weekly email becomes noise.
            print("nothing to report; no digest sent "
                  "(set digest.send_when_empty: true to change that)")
        else:
            mailer.send(as_message(digest))
            print(f"sent to {mailer.to}: {digest.subject}")
            sent = True

        # The watermark records what was REPORTED, so an unsent digest must
        # not move it. It used to: a week with nothing to say still closed the
        # window, and a listing that became surfaced later -- a backfill, a
        # lexicon change, a gate it now passes -- carried a `first_seen` older
        # than the watermark and was never "new" to any future digest.
        if sent and not args.no_watermark:
            store.set_last_digest(today)
            # Same condition as the watermark, for the same reason: this is a
            # record of what he was actually shown.
            record_shown(store, digest)
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
