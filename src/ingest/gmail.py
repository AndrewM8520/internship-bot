"""Gmail ingest over IMAP. Strictly read-only.

The mailbox is the one irreplaceable thing in this project -- a bug that marks
a hundred alerts as read, or worse, is not recoverable, and it destroys the
fixture archive that PLAN.md s10 says is the difference between a ten-minute
parser fix and an afternoon. So read-only is enforced structurally, not by
being careful:

  * SELECT is always issued with readonly=True, i.e. EXAMINE. The server
    itself then refuses any mutation on that mailbox.
  * FETCH always uses BODY.PEEK[], never BODY[], so the \\Seen flag is never
    set as a side effect of reading.
  * STORE, EXPUNGE, COPY and DELETE do not appear anywhere in this module.

Everything else mirrors src/ingest/adzuna.py deliberately: raw messages are
cached to disk BEFORE parsing, and --replay-mail re-parses the newest cached
run with zero network. Parser iteration has to be free, because email
templates are the part of this system guaranteed to break eventually.

Queries are by LABEL, not sender (PLAN.md s5): Gmail exposes each label as an
IMAP folder, so `src/gradconnection` is a real folder name. When a sender
changes their From address the Gmail-side filter is the only thing that needs
touching.
"""

from __future__ import annotations

import email
import imaplib
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import Path

from src.config import MAIL_DIR, Config
from src.models import Job
from src.parsers import known_sources, parse_message

#: IMAP responses are bytes; UIDs are numeric.
_UIDVALIDITY = re.compile(rb"UIDVALIDITY\s+(\d+)")
_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]")


@dataclass
class SourceStats:
    folder: str = ""
    messages_seen: int = 0
    messages_parsed: int = 0
    listings: int = 0
    empty_messages: int = 0      # parsed to zero listings: the parser-rot signal
    uid_range: str = ""
    error: str = ""


@dataclass
class MailFetchStats:
    per_source: dict[str, SourceStats] = field(default_factory=dict)
    replayed_from: str | None = None
    run_id: str | None = None
    skipped_sources: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def replayed(self) -> bool:
        return self.replayed_from is not None

    @property
    def messages_seen(self) -> int:
        return sum(s.messages_seen for s in self.per_source.values())

    @property
    def listings(self) -> int:
        return sum(s.listings for s in self.per_source.values())

    @property
    def empty_messages(self) -> int:
        return sum(s.empty_messages for s in self.per_source.values())


def configured_labels(config: Config, sources: set[str] | None = None) -> list[dict]:
    """Label entries from config, filtered to those with a registered parser.

    A label with no parser is not fetched at all -- downloading mail nothing
    can read would spend the user's fixture budget and produce a run report
    full of phantom "0 listings" rows.
    """
    labels = config.get("gmail.labels", []) or []
    out = []
    for entry in labels:
        source = entry.get("source")
        if not source or source not in known_sources():
            continue
        if sources is not None and source not in sources:
            continue
        out.append(entry)
    return out


def _run_dir(run_id: str) -> Path:
    return MAIL_DIR / run_id


def newest_cached_run() -> str | None:
    if not MAIL_DIR.exists():
        return None
    runs = sorted(p.name for p in MAIL_DIR.iterdir() if p.is_dir())
    return runs[-1] if runs else None


def app_password() -> str:
    """Google displays app passwords as 'abcd efgh ijkl mnop'.

    Pasting that verbatim is the obvious thing to do, and the spaces are not
    part of the password -- so strip whitespace here rather than let the user
    debug an AUTHENTICATIONFAILED that says nothing about spaces.
    """
    return "".join(Config.secret("GMAIL_APP_PASSWORD").split())


def _connect(config: Config) -> imaplib.IMAP4_SSL:
    host = config.get("gmail.host", "imap.gmail.com")
    address = Config.secret("GMAIL_ADDRESS")
    conn = imaplib.IMAP4_SSL(host)
    conn.login(address, app_password())
    return conn


def _uidvalidity(conn, folder: str) -> int | None:
    try:
        status, data = conn.status(f'"{folder}"', "(UIDVALIDITY)")
    except imaplib.IMAP4.error:
        return None
    if status != "OK" or not data:
        return None
    found = _UIDVALIDITY.search(data[0] if isinstance(data[0], bytes) else b"")
    return int(found.group(1)) if found else None


def _search_uids(conn, *, last_uid: int | None, lookback_days: int) -> list[int]:
    """UIDs to fetch, newest-watermark first with a date fallback.

    `UID SEARCH UID n:*` has a trap: the `*` is the highest UID in the
    mailbox, and RFC 3501 ranges are unordered, so when the mailbox has not
    grown the server returns that highest UID anyway -- i.e. the newest
    message comes back forever, re-parsed on every run. Hence the explicit
    `uid > last_uid` filter below rather than trusting the range.
    """
    if last_uid:
        criteria = (f"UID {last_uid + 1}:*",)
    else:
        since = (datetime.now(UTC).date() - timedelta(days=lookback_days))
        criteria = ("SINCE", since.strftime("%d-%b-%Y"))

    status, data = conn.uid("SEARCH", None, *criteria)
    if status != "OK" or not data or not data[0]:
        return []
    uids = [int(tok) for tok in data[0].split()]
    if last_uid:
        uids = [u for u in uids if u > last_uid]
    return sorted(uids)


def _fetch_raw(conn, uid: int) -> bytes | None:
    """BODY.PEEK[] -- never BODY[]. PEEK is what keeps \\Seen untouched."""
    status, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
    if status != "OK" or not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) > 1 and isinstance(item[1], bytes):
            return item[1]
    return None


def _cache(run_id: str, source: str, uid: int, raw: bytes) -> Path:
    out_dir = _run_dir(run_id) / _SAFE_NAME.sub("_", source)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{uid:08d}.eml"
    path.write_bytes(raw)
    return path


def _parse_raw(raw: bytes, source: str, today: date, stats: SourceStats) -> list[Job]:
    try:
        msg: Message = email.message_from_bytes(raw)
    except Exception as exc:                      # malformed MIME, keep going
        stats.error = f"unparseable message: {exc}"
        return []
    stats.messages_parsed += 1
    jobs = parse_message(source, msg, today)
    if not jobs:
        stats.empty_messages += 1
    stats.listings += len(jobs)
    return jobs


def fetch(
    config: Config,
    store=None,
    *,
    replay: bool = False,
    sources: set[str] | None = None,
    connection=None,
) -> tuple[list[Job], MailFetchStats]:
    """Fetch (or replay) alert mail and parse it into Jobs.

    `store` carries the per-folder UID watermark; pass None to re-read the
    whole lookback window. `connection` injects a fake IMAP object in tests.
    """
    # LOCAL date, not UTC. Every user-facing date in this system is local:
    # "closes in 3 days", the Saturday 09:00 digest, the `since` watermark
    # written by run_digest.py. Sydney is UTC+10, so between midnight and
    # 10am local the UTC date is still yesterday -- and the ingest timer
    # fires at 07:30, squarely inside that window. Stamping first_seen in UTC
    # there dates every listing a day early and makes it look older than it
    # is to the digest's "new since" comparison.
    today = date.today()
    stats = MailFetchStats()

    if replay:
        return _replay(config, today, stats, sources)

    labels = configured_labels(config, sources)
    if not labels:
        return [], stats

    try:
        conn = connection or _connect(config)
    except (imaplib.IMAP4.error, OSError) as exc:
        stats.errors.append(f"IMAP connect/login failed: {exc}")
        return [], stats

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    stats.run_id = run_id
    lookback = int(config.get("gmail.lookback_days", 14))
    max_messages = int(config.get("gmail.max_messages_per_label", 200))
    jobs: list[Job] = []

    try:
        for entry in labels:
            source = entry["source"]
            folder = entry["folder"]
            source_stats = SourceStats(folder=folder)
            stats.per_source[source] = source_stats

            try:
                jobs.extend(
                    _fetch_folder(
                        conn, store, run_id, source, folder, today,
                        source_stats, lookback, max_messages,
                    )
                )
            except (imaplib.IMAP4.error, OSError) as exc:
                # One broken folder must not cost the other four.
                source_stats.error = str(exc)
                stats.errors.append(f"{folder}: {exc}")
    finally:
        if connection is None:
            try:
                conn.logout()
            except (imaplib.IMAP4.error, OSError):
                pass

    return jobs, stats


def _fetch_folder(
    conn, store, run_id: str, source: str, folder: str, today: date,
    stats: SourceStats, lookback: int, max_messages: int,
) -> list[Job]:
    # readonly=True issues EXAMINE. The server enforces read-only from here.
    status, _ = conn.select(f'"{folder}"', readonly=True)
    if status != "OK":
        stats.error = f"cannot select folder (is the Gmail label named {folder!r}?)"
        return []

    validity = _uidvalidity(conn, folder)
    last_uid = None
    if store is not None:
        state = store.get_mail_state(folder)
        if state and validity is not None and state["uidvalidity"] == validity:
            last_uid = state["last_uid"]
        elif state:
            # UIDVALIDITY changed: the server has renumbered and every stored
            # UID is now meaningless. Fall back to the date window rather than
            # trusting a watermark that points at a different message.
            stats.error = "UIDVALIDITY changed; falling back to date window"

    uids = _search_uids(conn, last_uid=last_uid, lookback_days=lookback)
    if len(uids) > max_messages:
        uids = uids[-max_messages:]            # newest, not oldest
    stats.messages_seen = len(uids)
    if uids:
        stats.uid_range = f"{uids[0]}-{uids[-1]}"

    jobs: list[Job] = []
    highest = last_uid or 0
    for uid in uids:
        raw = _fetch_raw(conn, uid)
        if raw is None:
            continue
        # Cache BEFORE parsing, so a parser bug never costs the message.
        _cache(run_id, source, uid, raw)
        jobs.extend(_parse_raw(raw, source, today, stats))
        highest = max(highest, uid)

    if store is not None and validity is not None and highest:
        store.set_mail_state(folder, validity, highest, today)
    return jobs


def _replay(
    config: Config, today: date, stats: MailFetchStats, sources: set[str] | None
) -> tuple[list[Job], MailFetchStats]:
    run_id = newest_cached_run()
    if run_id is None:
        stats.errors.append("--replay-mail requested but data/mail/ has no cached runs")
        return [], stats

    stats.replayed_from = run_id
    stats.run_id = run_id
    jobs: list[Job] = []

    for source_dir in sorted(_run_dir(run_id).iterdir()):
        if not source_dir.is_dir():
            continue
        source = source_dir.name
        if sources is not None and source not in sources:
            continue
        if source not in known_sources():
            stats.skipped_sources.append(source)
            continue

        source_stats = SourceStats(folder=f"(cache) {source}")
        stats.per_source[source] = source_stats
        for path in sorted(source_dir.glob("*.eml")):
            try:
                raw = path.read_bytes()
            except OSError as exc:
                stats.errors.append(f"{path.name}: {exc}")
                continue
            source_stats.messages_seen += 1
            jobs.extend(_parse_raw(raw, source, today, source_stats))

    return jobs, stats
