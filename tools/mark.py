#!/usr/bin/env python3
"""Set status / applied date / notes on a job from the terminal.

    python tools/mark.py --list shortlisted
    python tools/mark.py --find "acoustics"
    python tools/mark.py <id> --status applied --date today --note "referred by Sam"

The sheet is the everyday way to do this from a phone. This is the terminal
equivalent, and it exists because the `sqlite3` CLI the design notes used to point
at is not installed here.

It writes through store.set_user_columns(), the one sanctioned path into the
user-owned columns -- so the status enum is validated, and nothing here can
touch a computed column even by accident.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.store import VALID_STATUSES, Store  # noqa: E402


def _print(job) -> None:
    flag = "" if job.status == "new" else f"  [{job.status}]"
    closing = f"  closes {job.closing_date}" if job.closing_date else ""
    print(f"  {job.score:5.1f}  {job.id[:8]}  {(job.company or '?')[:22]:<22} "
          f"{job.title[:44]:<46}{closing}{flag}")
    if job.notes:
        print(f"          note: {job.notes}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Mark a job.")
    p.add_argument("job_id", nargs="?", help="id, or a unique prefix of one")
    p.add_argument("--status", choices=sorted(VALID_STATUSES))
    p.add_argument("--date", help="applied date: YYYY-MM-DD, or 'today'")
    p.add_argument("--note")
    p.add_argument("--find", help="list jobs matching a title/company substring")
    p.add_argument("--list", dest="list_status", nargs="?", const="__any__",
                   help="list jobs, optionally filtered by status")
    p.add_argument("--db", default=None)
    args = p.parse_args(argv)

    store = Store(args.db) if args.db else Store()
    try:
        jobs = sorted(store.all_jobs(), key=lambda j: j.score, reverse=True)

        if args.find:
            needle = args.find.lower()
            hits = [j for j in jobs
                    if needle in j.title.lower() or needle in (j.company or "").lower()]
            for job in hits[:40]:
                _print(job)
            print(f"\n  {len(hits)} match(es)")
            return 0

        if args.list_status:
            wanted = args.list_status
            hits = [j for j in jobs if wanted == "__any__" or j.status == wanted]
            for job in hits[:60]:
                _print(job)
            print(f"\n  {len(hits)} job(s)")
            return 0

        if not args.job_id:
            p.error("give a job id, or use --find / --list")

        matches = [j for j in jobs if j.id.startswith(args.job_id)]
        if not matches:
            print(f"no job whose id starts with {args.job_id!r}", file=sys.stderr)
            return 1
        if len(matches) > 1:
            print(f"{args.job_id!r} is ambiguous:", file=sys.stderr)
            for job in matches:
                _print(job)
            return 1

        job = matches[0]
        applied = args.date
        if applied == "today":
            applied = date.today().isoformat()
        if not any((args.status, applied, args.note)):
            _print(job)
            print(f"\n  {job.url}")
            return 0

        store.set_user_columns(
            job.id, status=args.status, applied_date=applied, notes=args.note
        )
        store.conn.commit()
        _print(store.get(job.id))
        print("\n  run `python run_sheet.py` to mirror this into the sheet")
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
