"""Read his mark emails back out of the bot's inbox. Strictly read-only.

The digest's mailto: links and his replies both land in the same mailbox the
alerts do -- the bot's own -- and are told apart from everything else by ONE
thing: they come from him. So this searches INBOX server-side for `FROM
<his address>` (no Gmail filter to set up, no label to spell right) and
checks the From header again in code, so a replayed or injected message is
held to the same rule.

Everything else is src/ingest/gmail.py's discipline, reused rather than
copied: EXAMINE and BODY.PEEK[] only, cache before parse, a per-folder UID
watermark that moves only once the marks are written. The cache is its own
directory (data/marks/) so it can never be mistaken for a run of alert mail
by --replay-mail's "newest cached run" lookup.
"""

from __future__ import annotations

import email
import imaplib
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.message import Message
from email.utils import parseaddr
from pathlib import Path

from src import marks as grammar
from src.config import MARKS_DIR, Config
from src.ingest import gmail, run_date
from src.parsers.mime import bodies, decode_header_value, sent_date, strip_html

#: Cache sub-folder name and mail_state key are both this, so a marks
#: watermark can never collide with an alert label's.
SOURCE = "marks"


@dataclass
class MarkStats:
    folder: str = ""
    messages_seen: int = 0
    #: Fetched but not from an allowed sender. Server-side FROM should make
    #: this zero; anything else is worth a line in the run report.
    rejected_senders: int = 0
    marks: int = 0
    applied: list[str] = field(default_factory=list)      # human lines
    unknown: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    fetch_failures: int = 0
    replayed_from: str | None = None
    error: str = ""

    @property
    def replayed(self) -> bool:
        return self.replayed_from is not None


def allowed_senders(config: Config) -> frozenset[str]:
    """Who may mark. Config first; otherwise whoever the digest goes to."""
    configured = config.get("marks.senders", []) or []
    if configured:
        return frozenset(s.strip().lower() for s in configured if s and s.strip())
    to = Config.secret("DIGEST_TO", required=False) or Config.secret(
        "GMAIL_ADDRESS", required=False
    )
    return frozenset({to.lower()}) if to else frozenset()


def _sender(msg: Message) -> str:
    return parseaddr(decode_header_value(msg.get("From")))[1].lower()


def message_text(msg: Message) -> str:
    """Subject, then body -- the mailto: puts the mark in the subject and a
    reply puts it in the body. Plain part preferred; HTML stripped otherwise."""
    html, plain = bodies(msg)
    body = plain or strip_html(html)
    return f"{decode_header_value(msg.get('Subject'))}\n{body}"


def _handle(raw: bytes, store, senders: frozenset[str], today: date,
            stats: MarkStats) -> None:
    try:
        msg = email.message_from_bytes(raw)
    except Exception as exc:                      # malformed MIME, keep going
        stats.error = f"unparseable message: {exc}"
        return
    if _sender(msg) not in senders:
        stats.rejected_senders += 1
        return
    found = grammar.parse(message_text(msg))
    stats.marks += len(found)
    if not found:
        return
    when = sent_date(msg) or today
    result = grammar.apply(store, found, when=when)
    grammar.note_unmatched(store, result.unmatched, when)
    stats.applied += [
        f"{a.job.company or '?'} — {a.job.title[:40]}: {a.previous} → {a.status}"
        for a in result.applied
    ]
    stats.unknown += result.unknown
    stats.ambiguous += result.ambiguous


def _run_dir(run_id: str) -> Path:
    return MARKS_DIR / run_id


def newest_cached_run() -> str | None:
    if not MARKS_DIR.exists():
        return None
    runs = sorted(p.name for p in MARKS_DIR.iterdir() if p.is_dir())
    return runs[-1] if runs else None


def fetch(config: Config, store, *, replay: bool = False, connection=None,
          today: date | None = None) -> MarkStats:
    """Fetch (or replay) his mark emails and apply them to the store.

    Unlike gmail.fetch this WRITES -- through store.set_user_columns(), the
    same door the sheet pull uses -- and so it also commits its own watermark:
    the moment a mark is written it is handled, and there is no later step
    for the watermark to wait on.
    """
    today = today or date.today()
    stats = MarkStats()
    if not config.get("marks.enabled", True):
        return stats

    senders = allowed_senders(config)
    if not senders:
        stats.error = "no sender to accept marks from (set DIGEST_TO or marks.senders)"
        return stats

    if replay:
        return _replay(store, senders, today, stats)

    folder = config.get("marks.folder", "INBOX")
    stats.folder = folder
    try:
        conn = connection or gmail._connect(config)
    except (imaplib.IMAP4.error, OSError) as exc:
        stats.error = f"IMAP connect/login failed: {exc}"
        return stats

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    lookback = int(config.get("gmail.lookback_days", 14))
    max_messages = int(config.get("gmail.max_messages_per_label", 200))
    try:
        _fetch_folder(conn, store, run_id, folder, senders, today, stats,
                      lookback, max_messages)
    except (imaplib.IMAP4.error, OSError) as exc:
        stats.error = str(exc)
    finally:
        if connection is None:
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError):
                pass
    return stats


def _fetch_folder(conn, store, run_id: str, folder: str, senders: frozenset[str],
                  today: date, stats: MarkStats, lookback: int, max_messages: int) -> None:
    status, _ = conn.select(f'"{folder}"', readonly=True)      # EXAMINE
    if status != "OK":
        stats.error = f"cannot select folder {folder!r}"
        return

    validity = gmail._uidvalidity(conn, folder)
    state = store.get_mail_state(SOURCE)
    last_uid = None
    if state and validity is not None and state["uidvalidity"] == validity:
        last_uid = state["last_uid"]

    # One search per sender, unioned: `OR` nests awkwardly past two terms and
    # there is rarely more than one address anyway.
    uids: set[int] = set()
    for sender in sorted(senders):
        uids.update(gmail._search_uids(
            conn, last_uid=last_uid, lookback_days=lookback,
            extra=("FROM", f'"{sender}"'),
        ))
    ordered = sorted(uids)[-max_messages:]
    stats.messages_seen = len(ordered)

    highest = last_uid or 0
    stalled = False
    for uid in ordered:
        raw = gmail._fetch_raw(conn, uid)
        if raw is None:
            stats.fetch_failures += 1
            stalled = True                 # the watermark stops here; see gmail
            continue
        _cache(run_id, uid, raw)           # before parsing, always
        _handle(raw, store, senders, today, stats)
        if not stalled:
            highest = max(highest, uid)

    if validity is not None and highest and highest != last_uid:
        store.set_mail_state(SOURCE, validity, highest, today)


def _cache(run_id: str, uid: int, raw: bytes) -> Path:
    out_dir = _run_dir(run_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{uid:08d}.eml"
    path.write_bytes(raw)
    return path


def _replay(store, senders: frozenset[str], today: date, stats: MarkStats) -> MarkStats:
    run_id = newest_cached_run()
    if run_id is None:
        # Not an error: --replay-mail is the default offline workflow and
        # most machines have never cached a mark.
        return stats
    stats.replayed_from = run_id
    stats.folder = f"(cache) {run_id}"
    today = run_date(run_id, today)
    for path in sorted(_run_dir(run_id).glob("*.eml")):
        stats.messages_seen += 1
        _handle(path.read_bytes(), store, senders, today, stats)
    return stats
