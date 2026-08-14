#!/usr/bin/env python3
"""Mail a one-line notice when a systemd unit fails. Wired as `OnFailure=`.

    python tools/report_failure.py internship-ingest.service

A failed ingest is otherwise visible only in journalctl. Nothing pushes: if
ingest has been failing for three weeks on an expired app password, Saturday's
digest still sends happily from the stale store and "0 new" is the only tell.
This is the push half of that fix; the pull half is the staleness line the
digest prints (src/digest.py:_staleness).

Uses the Mailer already configured for the digest, so it needs no new
credential and no third-party service. It is deliberately quiet on its own
failure: a notifier that crashes inside a failure handler produces a second
failed unit and no more information than the first.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import load_config  # noqa: E402
from src.notify import Mailer, Message  # noqa: E402

TAIL_LINES = 25


def journal_tail(unit: str) -> str:
    """The last few log lines, best effort.

    Read here rather than left for the reader because the whole point is that
    nobody is watching the journal -- an alert that only says "go and look"
    is an alert that gets looked at on Tuesday.
    """
    try:
        done = subprocess.run(
            ["journalctl", "--user", "-u", unit, "-n", str(TAIL_LINES),
             "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=20, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"(could not read the journal: {type(exc).__name__})"
    return (done.stdout or done.stderr or "").strip() or "(no journal output)"


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    unit = argv[0] if argv else "internship-bot"
    tail = journal_tail(unit)

    text = (
        f"{unit} failed.\n\n"
        f"Last {TAIL_LINES} journal lines:\n\n{tail}\n\n"
        f"  systemctl --user status {unit}\n"
        f"  journalctl --user -u {unit} -n 100\n"
    )
    html = (
        f'<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,'
        f'sans-serif;font-size:15px"><p><b>{unit}</b> failed.</p>'
        f'<pre style="background:#f6f6f6;padding:10px;border-radius:4px;'
        f'white-space:pre-wrap;font-size:13px">{tail}</pre></div>'
    )

    try:
        Mailer(load_config()).send(
            Message(subject=f"[internships] {unit} FAILED", html=html, text=text)
        )
    except Exception as exc:                  # noqa: BLE001 - see the docstring
        print(f"could not send the failure notice: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 0
    print(f"failure notice sent for {unit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
