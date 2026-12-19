#!/usr/bin/env python3
"""Capture real alert emails as redacted test fixtures.

    python tools/capture_mail.py --label src/gradconnection --source gradconnection
    python tools/capture_mail.py --list            # show every folder Gmail exposes
    python tools/capture_mail.py --label src/seek --limit 5 --out tests/fixtures/email

docs/plan.md s10: "Save real alert emails as fixtures from day one. When a parser
breaks in four months, a fixture directory is the difference between a
ten-minute fix and an afternoon re-deriving what the email used to look like."

Fixtures get COMMITTED, so everything personal is stripped before the file is
written. What gets redacted:

  * the alert inbox address, everywhere it appears -- headers and body alike
  * routing headers that carry it indirectly (Received, Delivered-To,
    Return-Path, DKIM/ARC signatures, List-Unsubscribe)
  * per-recipient tracking tokens inside click-wrapper URLs

That last one is the subtle one, and it is done in a way that keeps the
fixture USEFUL: the wrapper shape is preserved and the destination is left
intact, so tests still exercise src/parsers/links.unwrap() -- only the
identifying token is replaced. A fixture with the wrappers flattened out would
pass while the real parser failed.

This tool is read-only against the mailbox, same as src/ingest/gmail.py:
EXAMINE and BODY.PEEK[] only.
"""

from __future__ import annotations

import argparse
import email
import imaplib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.config import PROJECT_ROOT, Config, MissingSecret, load_config  # noqa: E402
from src.ingest.gmail import app_password  # noqa: E402
from src.parsers.redact import find_leaks, redact  # noqa: E402

DEFAULT_OUT = PROJECT_ROOT / "tests" / "fixtures" / "email"

_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def list_folders(conn) -> None:
    status, data = conn.list()
    if status != "OK":
        print("could not list folders", file=sys.stderr)
        return
    print("\nFolders Gmail is exposing (labels appear as '/'-delimited names):\n")
    for line in data:
        text = line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
        name = text.split(' "/" ')[-1].strip().strip('"')
        marker = "  <- a src/ label" if name.startswith("src/") else ""
        print(f"  {name}{marker}")
    print()


def capture(conn, folder: str, source: str, out_root: Path, limit: int,
            inbox: str) -> int:
    status, _ = conn.select(f'"{folder}"', readonly=True)   # EXAMINE
    if status != "OK":
        print(f"cannot select {folder!r} -- is that the exact Gmail label name?",
              file=sys.stderr)
        print("run with --list to see what the server exposes.", file=sys.stderr)
        return 0

    status, data = conn.uid("SEARCH", None, "ALL")
    if status != "OK" or not data or not data[0]:
        print(f"{folder}: no messages")
        return 0

    uids = [int(t) for t in data[0].split()][-limit:]
    out_dir = out_root / _SAFE.sub("_", source)
    out_dir.mkdir(parents=True, exist_ok=True)

    written = problems = 0
    for uid in uids:
        status, fetched = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")  # never BODY[]
        if status != "OK":
            continue
        raw = next(
            (i[1] for i in fetched
             if isinstance(i, tuple) and len(i) > 1 and isinstance(i[1], bytes)),
            None,
        )
        if raw is None:
            continue

        msg = email.message_from_bytes(raw)
        subject = (msg.get("Subject") or "").strip()
        path = out_dir / f"{uid:08d}.eml"
        cleaned = redact(raw, inbox)
        path.write_bytes(cleaned)

        found = find_leaks(cleaned, inbox)
        for problem in found:
            print(f"  REDACTION FAILURE {path.name}: {problem}", file=sys.stderr)
        problems += len(found)
        written += 1
        print(f"  {path.relative_to(PROJECT_ROOT)}  {subject[:70]}")

    print(f"\n{written} message(s) written to {out_dir.relative_to(PROJECT_ROOT)}")
    if problems:
        print(f"{problems} REDACTION FAILURE(S) -- do not commit these.",
              file=sys.stderr)
    else:
        print("Redaction verified. Still eyeball one before committing.")
    return written


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", help="Gmail label / IMAP folder, e.g. src/seek")
    parser.add_argument("--source", help="parser source name (default: label basename)")
    parser.add_argument("--limit", type=int, default=10, help="newest N messages")
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--list", action="store_true", dest="list_only",
                        help="list folders and exit")
    args = parser.parse_args(argv)

    if not args.label and not args.list_only:
        parser.error("one of --label or --list is required")

    config = load_config()
    try:
        inbox = Config.secret("GMAIL_ADDRESS")
        password = app_password()
    except MissingSecret as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        return 2

    host = config.get("gmail.host", "imap.gmail.com")
    try:
        conn = imaplib.IMAP4_SSL(host)
        conn.login(inbox, password)
    except (imaplib.IMAP4.error, OSError) as exc:
        print(f"\nIMAP login failed: {exc}\n"
              "  * the password must be a 16-character APP password, not the "
              "account password\n  * 2FA must be on for the account\n",
              file=sys.stderr)
        return 2

    try:
        if args.list_only:
            list_folders(conn)
            return 0
        source = args.source or args.label.rstrip("/").split("/")[-1]
        capture(conn, args.label, source, Path(args.out), args.limit, inbox)
    finally:
        try:
            conn.logout()
        except (imaplib.IMAP4.error, OSError):
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
