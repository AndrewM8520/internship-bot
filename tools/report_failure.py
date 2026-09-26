#!/usr/bin/env python3
"""Mail a one-line notice when a scheduled run fails.

    python tools/report_failure.py internship-ingest.service

Under systemd it is wired as `OnFailure=` and reads the unit's journal. In
the container (deploy/container-run.sh) there is no journal: the runner sets
INTERNSHIP_LOG_FILE to the data/logs/<unit>.log it appended to, and the tail
comes from there instead.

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

import html
import os
import subprocess
import sys
from collections import deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import load_config  # noqa: E402
from src.notify import Mailer, Message  # noqa: E402

TAIL_LINES = 25

#: Set by deploy/container-run.sh: the log it appended the failed run to.
LOG_FILE_ENV = "INTERNSHIP_LOG_FILE"


def log_tail(path: str | os.PathLike[str]) -> str:
    """The last TAIL_LINES of a log file, best effort (the container case)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            last = deque(fh, maxlen=TAIL_LINES)
    except OSError as exc:
        return f"(could not read {path}: {type(exc).__name__})"
    return "".join(last).strip() or f"(no output in {path})"


def journal_tail(unit: str) -> str:
    """The last few log lines, best effort (the systemd case).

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
    log_file = os.environ.get(LOG_FILE_ENV)

    # Where the tail came from decides how the reader should look further:
    # the journal under systemd, the bind-mounted log file on the NAS.
    if log_file:
        tail = log_tail(log_file)
        where = f"Last {TAIL_LINES} lines of {log_file}"
        how_to_look = (
            f"  tail -n 100 {log_file}   (data/logs/ in the checkout on the host)\n"
            f"  docker logs <container>   (the same lines, via supercronic)\n"
        )
    else:
        tail = journal_tail(unit)
        where = f"Last {TAIL_LINES} journal lines"
        how_to_look = (
            f"  systemctl --user status {unit}\n"
            f"  journalctl --user -u {unit} -n 100\n"
        )

    text = f"{unit} failed.\n\n{where}:\n\n{tail}\n\n{how_to_look}"
    html_body = (
        f'<div style="font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,'
        f'sans-serif;font-size:15px"><p><b>{html.escape(unit)}</b> failed.</p>'
        f'<pre style="background:#f6f6f6;padding:10px;border-radius:4px;'
        f'white-space:pre-wrap;font-size:13px">{html.escape(tail)}</pre>'
        f'<pre style="font-size:13px">{html.escape(how_to_look)}</pre></div>'
    )

    try:
        Mailer(load_config()).send(
            Message(subject=f"[internships] {unit} FAILED", html=html_body,
                    text=text)
        )
    except Exception as exc:                  # noqa: BLE001 - see the docstring
        print(f"could not send the failure notice: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 0
    print(f"failure notice sent for {unit}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
