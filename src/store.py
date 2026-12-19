"""SQLite store. The source of truth from day one.

The Google Sheet in Phase 3 becomes a projection synced from this, not the
store itself. That inversion is what makes docs/plan.md s7's "must never clobber"
rule structural instead of a matter of discipline:

  * `id` is a surrogate uuid assigned on first sight, never a content hash.
  * USER_COLUMNS are excluded from the update allowlist, so no code path in
    the pipeline can write them even by accident.
  * migrate_norms() re-normalises rows in place with `id` preserved, giving
    normalisation changes a migration path a hash could never have.
"""

from __future__ import annotations

import sqlite3
from dataclasses import fields
from datetime import date
from pathlib import Path
from typing import Iterable

from src.config import DB_PATH
from src.models import Job

#: Hand-typed by the user. The pipeline never writes these.
USER_COLUMNS = frozenset({"status", "applied_date", "notes", "status_date"})

#: docs/plan.md s7. Enforced on the way in from the sheet, where a human can type
#: anything at all into the cell.
VALID_STATUSES = frozenset({
    "new", "shortlisted", "applied", "interviewing", "rejected", "not_interested",
    # "Not for my year group YET" (2026-09-29). Hidden for the calendar year
    # it was said in, then offered again -- unlike not_interested, which is
    # for good. src/surfacing.py:is_held.
    "not_yet",
})

#: Set once, on insert, then never overwritten.
IMMUTABLE_COLUMNS = frozenset({"id", "first_seen", "source"})

ALL_COLUMNS = tuple(f.name for f in fields(Job))

#: The allowlist every update goes through.
COMPUTED_COLUMNS = tuple(
    c for c in ALL_COLUMNS if c not in USER_COLUMNS and c not in IMMUTABLE_COLUMNS
)

_DATE_COLUMNS = ("posted_date", "closing_date", "first_seen", "last_seen",
                 "applied_date", "status_date", "round_started")
_BOOL_COLUMNS = ("citizenship_required", "salary_is_estimated", "description_is_complete")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id                      TEXT PRIMARY KEY,
    source_ids              TEXT NOT NULL DEFAULT '',
    title                   TEXT NOT NULL DEFAULT '',
    company                 TEXT NOT NULL DEFAULT '',
    location                TEXT NOT NULL DEFAULT '',
    url                     TEXT NOT NULL DEFAULT '',
    source                  TEXT NOT NULL DEFAULT '',
    all_sources             TEXT NOT NULL DEFAULT '',
    description             TEXT NOT NULL DEFAULT '',
    company_norm            TEXT NOT NULL DEFAULT '',
    title_norm              TEXT NOT NULL DEFAULT '',
    location_city           TEXT NOT NULL DEFAULT '',
    location_state          TEXT NOT NULL DEFAULT '',
    location_bucket         TEXT NOT NULL DEFAULT 'unknown',
    norm_version            INTEGER NOT NULL DEFAULT 0,
    eligibility_verdict     TEXT NOT NULL DEFAULT 'unknown',
    eligibility_confidence  TEXT NOT NULL DEFAULT 'low',
    eligibility_evidence    TEXT NOT NULL DEFAULT '',
    description_is_complete INTEGER NOT NULL DEFAULT 0,
    role_level              TEXT NOT NULL DEFAULT 'unclear',
    role_level_evidence     TEXT NOT NULL DEFAULT '',
    relevance               TEXT NOT NULL DEFAULT 'unclear',
    relevance_evidence      TEXT NOT NULL DEFAULT '',
    citizenship_required    INTEGER NOT NULL DEFAULT 0,
    salary_min              REAL,
    salary_max              REAL,
    salary_is_estimated     INTEGER NOT NULL DEFAULT 0,
    salary_period           TEXT NOT NULL DEFAULT '',
    posted_date             TEXT,
    closing_date            TEXT,
    first_seen              TEXT,
    last_seen               TEXT,
    score                   REAL NOT NULL DEFAULT 0,
    score_reason            TEXT NOT NULL DEFAULT '',
    round_started           TEXT,
    -- user-owned below this line --
    status                  TEXT NOT NULL DEFAULT 'new',
    applied_date            TEXT,
    notes                   TEXT NOT NULL DEFAULT '',
    status_date             TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_company_norm ON jobs(company_norm);
CREATE INDEX IF NOT EXISTS idx_jobs_source_ids   ON jobs(source_ids);
CREATE INDEX IF NOT EXISTS idx_jobs_score        ON jobs(score DESC);

-- Per-folder IMAP watermark, so a re-run does not re-download the mailbox.
-- uidvalidity is stored alongside last_uid because a UID is only meaningful
-- within one UIDVALIDITY generation; when the server renumbers, the watermark
-- must be discarded rather than trusted (see src/ingest/gmail.py).
CREATE TABLE IF NOT EXISTS mail_state (
    folder       TEXT PRIMARY KEY,
    uidvalidity  INTEGER NOT NULL,
    last_uid     INTEGER NOT NULL,
    last_run     TEXT
);

-- What has already been sent. Both tables exist to answer one question --
-- "is this new to the READER?" -- which is not the same as "is this new to
-- the store". An urgent alert that re-fires every two days until the
-- deadline passes trains you to ignore it, which costs more than missing it.
CREATE TABLE IF NOT EXISTS digest_state (
    name      TEXT PRIMARY KEY,
    last_run  TEXT NOT NULL
);
-- One row per source per LIVE fetch (src/health.py). What lets the digest say
-- "the mailbox has not worked for nine days" instead of sending happily from
-- whatever Adzuna found. Never written by a replay.
CREATE TABLE IF NOT EXISTS source_runs (
    source    TEXT NOT NULL,
    run_at    TEXT NOT NULL,
    ok        INTEGER NOT NULL,
    listings  INTEGER NOT NULL DEFAULT 0,
    messages  INTEGER NOT NULL DEFAULT 0,
    empty     INTEGER NOT NULL DEFAULT 0,
    error     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source, run_at)
);

-- Small facts about the store itself. Today: the fingerprint of the
-- classifier rules the rows were last classified under (src/reclassify.py).
CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts_sent (
    job_id   TEXT NOT NULL,
    kind     TEXT NOT NULL,
    sent_at  TEXT NOT NULL,
    PRIMARY KEY (job_id, kind)
);

-- The user columns as the sheet push LAST WROTE them (src/sheet.py). What
-- lets the pull tell a cell I typed from a cell we put there: a sheet value
-- equal to this row is our own echo, not an edit, and must not overrule a
-- status set since by email or by tools/mark.py. Without it, `later` then
-- `applied` from the digest was reverted by the next sync -- the sheet still
-- said `shortlisted`, and the sheet "wins".
CREATE TABLE IF NOT EXISTS sheet_mirror (
    job_id        TEXT PRIMARY KEY,
    status        TEXT NOT NULL DEFAULT '',
    applied_date  TEXT NOT NULL DEFAULT '',
    notes         TEXT NOT NULL DEFAULT ''
);

-- Per-employer careers-page state (docs/plan.md s6). content_hash is what makes
-- "something changed at Cochlear" answerable without parsing the page.
--
-- consecutive_errors is the rot detector, and the direct analogue of the
-- `empty` column in the mail summary: a moved careers URL does not raise, it
-- quietly returns a 404 body or a page with no listings on it. A count that
-- keeps climbing is the only signal that an employer has silently dropped out.
CREATE TABLE IF NOT EXISTS watchlist_state (
    slug               TEXT PRIMARY KEY,
    url                TEXT NOT NULL DEFAULT '',
    content_hash       TEXT NOT NULL DEFAULT '',
    last_checked       TEXT,
    last_changed       TEXT,
    http_status        INTEGER,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    listing_count      INTEGER NOT NULL DEFAULT 0
);
"""


def to_date(value) -> date | None:
    """A stored ISO date (or a date) -> date. None for anything else."""
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def row_to_job(row: sqlite3.Row) -> Job:
    kwargs = {}
    for column in ALL_COLUMNS:
        value = row[column]
        if column in _DATE_COLUMNS:
            value = to_date(value)
        elif column in _BOOL_COLUMNS:
            value = bool(value)
        kwargs[column] = value
    return Job(**kwargs)


class Store:
    def __init__(self, path: Path | str = DB_PATH):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The ingest and the digest are separate processes on separate
        # timers, and after a catch-up boot they can overlap. In the default
        # rollback journal a reader blocks a writer and the 5s default
        # timeout turns that into "database is locked" -- the digest errors
        # and I get nothing until next Saturday. WAL lets a reader and a
        # writer proceed together; the timeout covers writer-vs-writer.
        self.conn = sqlite3.connect(self.path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._add_missing_columns()
        self.conn.commit()

    #: Column type/default by name, for tables that already exist. CREATE
    #: TABLE IF NOT EXISTS is a no-op on a populated database, so a new field
    #: on Job would otherwise raise "no such column" against every store
    #: written before it -- and dropping the table to fix that would discard
    #: the user's hand-typed status and notes, which is the one thing this
    #: whole design exists to prevent.
    _COLUMN_SQL = {
        "role_level": "TEXT NOT NULL DEFAULT 'unclear'",
        "role_level_evidence": "TEXT NOT NULL DEFAULT ''",
        "relevance": "TEXT NOT NULL DEFAULT 'unclear'",
        "relevance_evidence": "TEXT NOT NULL DEFAULT ''",
        "relocation_support": "TEXT NOT NULL DEFAULT 'unclear'",
        "relocation_evidence": "TEXT NOT NULL DEFAULT ''",
        "salary_period": "TEXT NOT NULL DEFAULT ''",
        "status_date": "TEXT",
        "round_started": "TEXT",
    }

    def _add_missing_columns(self) -> list[str]:
        existing = {
            row["name"] for row in self.conn.execute("PRAGMA table_info(jobs)")
        }
        added = []
        for column in ALL_COLUMNS:
            if column in existing:
                continue
            definition = self._COLUMN_SQL.get(column)
            if definition is None:
                raise RuntimeError(
                    f"Job has a column {column!r} with no migration defined; "
                    f"add it to Store._COLUMN_SQL"
                )
            self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {column} {definition}")
            added.append(column)
        return added

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_exc) -> None:
        self.conn.commit()
        self.close()

    # -- reads ---------------------------------------------------------------

    def all_jobs(self) -> list[Job]:
        cur = self.conn.execute("SELECT * FROM jobs")
        return [row_to_job(r) for r in cur.fetchall()]

    def get(self, job_id: str) -> Job | None:
        cur = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        row = cur.fetchone()
        return row_to_job(row) if row else None

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    # -- writes --------------------------------------------------------------

    def insert(self, job: Job) -> None:
        row = job.to_row()
        cols = ", ".join(ALL_COLUMNS)
        marks = ", ".join("?" for _ in ALL_COLUMNS)
        self.conn.execute(
            f"INSERT INTO jobs ({cols}) VALUES ({marks})",
            [row[c] for c in ALL_COLUMNS],
        )

    def update_computed(self, job: Job) -> None:
        """Update only COMPUTED_COLUMNS.

        status / applied_date / notes are not in the allowlist, so a re-run
        physically cannot clobber them.
        """
        row = job.to_row()
        assignments = ", ".join(f"{c} = ?" for c in COMPUTED_COLUMNS)
        self.conn.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ?",
            [row[c] for c in COMPUTED_COLUMNS] + [job.id],
        )

    def update_scores(self, rows: Iterable[tuple[str, float, str]]) -> int:
        """Write `score` and `score_reason`, and nothing else.

        Not update_computed(): that rewrites every computed column from the
        object in hand, `last_seen` included, and a rescore must never be able
        to make a listing look more recently seen than it was -- aging is
        keyed on that column.
        """
        rows = list(rows)
        self.conn.executemany(
            "UPDATE jobs SET score = ?, score_reason = ? WHERE id = ?",
            [(score, reason, job_id) for job_id, score, reason in rows],
        )
        self.conn.commit()
        return len(rows)

    def update_classification(self, rows) -> int:
        """Write classifier output for `(job_id, {column: value})` pairs.

        Restricted to reclassify.CLASSIFICATION_COLUMNS for the same reason
        update_scores is restricted: re-running the rules over a stored row
        must not be able to touch when it was seen, or what the user typed.
        """
        from src.reclassify import CLASSIFICATION_COLUMNS

        rows = list(rows)
        assignments = ", ".join(f"{c} = ?" for c in CLASSIFICATION_COLUMNS)
        self.conn.executemany(
            f"UPDATE jobs SET {assignments} WHERE id = ?",
            [[values[c] for c in CLASSIFICATION_COLUMNS] + [job_id]
             for job_id, values in rows],
        )
        self.conn.commit()
        return len(rows)

    def record_source_run(self, when, run) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO source_runs "
            "(source, run_at, ok, listings, messages, empty, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (run.source, when.isoformat(timespec="seconds"), int(run.ok),
             run.listings, run.messages, run.empty, run.error),
        )
        self.conn.commit()

    def source_runs(self, limit_per_source: int = 30) -> list[dict]:
        """Newest first. Capped per source: health only ever asks about the
        recent past, and this table grows by ~20 rows a run."""
        cur = self.conn.execute(
            "SELECT * FROM ("
            "  SELECT *, ROW_NUMBER() OVER ("
            "    PARTITION BY source ORDER BY run_at DESC) AS n FROM source_runs"
            ") WHERE n <= ? ORDER BY run_at DESC",
            (limit_per_source,),
        )
        return [dict(row) for row in cur.fetchall()]

    def ingest_dates(self) -> list[date]:
        """Every day a live fetch was recorded, oldest first. A replay
        records none, so these are the days the bot was actually looking --
        what dedupe.starts_new_round measures a listing's silence against."""
        cur = self.conn.execute(
            "SELECT DISTINCT substr(run_at, 1, 10) FROM source_runs ORDER BY 1"
        )
        return [date.fromisoformat(row[0]) for row in cur.fetchall()]

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def upsert_many(self, jobs: Iterable[Job], existing_ids: set[str]) -> tuple[int, int]:
        inserted = updated = 0
        for job in jobs:
            if job.id in existing_ids:
                self.update_computed(job)
                updated += 1
            else:
                self.insert(job)
                inserted += 1
        self.conn.commit()
        return inserted, updated

    def delete(self, job_id: str) -> None:
        """Remove a row. Only merge() may call this, for the duplicate half of
        a pair it has just folded into the survivor: nothing else in the
        project deletes a listing."""
        self.conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    def set_user_columns(
        self, job_id: str, *, status=None, applied_date=None, notes=None,
        when: date | None = None,
    ) -> bool:
        """The ONLY way anything new is written into USER_COLUMNS. Returns
        True if anything changed. (merge() moves what I already said from a
        duplicate row onto its survivor; it originates nothing.)

        Three callers, all carrying something the USER said: src/sheet.py
        pulling back what I typed into the sheet, src/marks.py applying an
        `applied` / `later` / `skip` I sent from the digest email, and
        tools/mark.py from the terminal. It is deliberately NOT a widening of
        update_computed()'s allowlist -- the pipeline still physically cannot
        touch these columns, and the guarantee in tests/test_store.py holds
        unchanged. The distinction that matters is provenance: this method
        writes what the user decided, never what the pipeline computed.

        Only non-None arguments are written, so clearing a field is an
        explicit "" rather than an accident of omission.

        `when` is the day I said it (default today) and is written to
        `status_date` alongside any status. It only ever moves FORWARD for an
        unchanged status: re-reading a cached `not yet` from last year must
        not restart this year's hold, and must not shorten one either.
        """
        updates: dict[str, object] = {}
        if status is not None:
            if status not in VALID_STATUSES:
                raise ValueError(
                    f"{status!r} is not a valid status; expected one of "
                    f"{', '.join(sorted(VALID_STATUSES))}"
                )
            updates["status"] = status
            said = (when or date.today()).isoformat()
            row = self.conn.execute(
                "SELECT status, status_date FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is not None and (
                row["status"] != status
                or not row["status_date"]
                or said > row["status_date"]
            ):
                updates["status_date"] = said
        if applied_date is not None:
            updates["applied_date"] = (
                applied_date.isoformat() if isinstance(applied_date, date)
                else str(applied_date)
            )
        if notes is not None:
            updates["notes"] = str(notes)

        if not updates:
            return False

        assignments = ", ".join(f"{c} = ?" for c in updates)
        cur = self.conn.execute(
            f"UPDATE jobs SET {assignments} WHERE id = ?",
            list(updates.values()) + [job_id],
        )
        return cur.rowcount > 0

    # -- what the sheet push last wrote --------------------------------------

    def get_sheet_mirror(self) -> dict[str, dict[str, str]]:
        cur = self.conn.execute(
            "SELECT job_id, status, applied_date, notes FROM sheet_mirror"
        )
        return {
            row["job_id"]: {"status": row["status"], "applied_date": row["applied_date"],
                            "notes": row["notes"]}
            for row in cur.fetchall()
        }

    def set_sheet_mirror(self, rows: dict[str, dict[str, str]]) -> None:
        """Record the user cells as just written to the sheet. Commits."""
        self.conn.executemany(
            "INSERT INTO sheet_mirror (job_id, status, applied_date, notes) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(job_id) DO UPDATE SET status = excluded.status, "
            "applied_date = excluded.applied_date, notes = excluded.notes",
            [(job_id, str(v.get("status", "") or ""), str(v.get("applied_date", "") or ""),
              str(v.get("notes", "") or ""))
             for job_id, v in rows.items()],
        )
        self.conn.commit()

    # -- what has already been sent -----------------------------------------

    def get_last_digest(self, name: str = "weekly") -> date | None:
        row = self.conn.execute(
            "SELECT last_run FROM digest_state WHERE name = ?", (name,)
        ).fetchone()
        return to_date(row["last_run"]) if row else None

    def set_last_digest(self, when: date, name: str = "weekly") -> None:
        self.conn.execute(
            "INSERT INTO digest_state (name, last_run) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET last_run = excluded.last_run",
            (name, when.isoformat()),
        )
        self.conn.commit()

    def already_alerted(self, kind: str = "urgent") -> set[str]:
        cur = self.conn.execute(
            "SELECT job_id FROM alerts_sent WHERE kind = ?", (kind,)
        )
        return {row["job_id"] for row in cur.fetchall()}

    def alerted_pairs(self, prefix: str) -> set[tuple[str, str]]:
        """(job_id, kind) for every kind starting with `prefix`. For kinds
        that carry a round or a year in their name ("back-2027")."""
        cur = self.conn.execute(
            "SELECT job_id, kind FROM alerts_sent WHERE substr(kind, 1, ?) = ?",
            (len(prefix), prefix),
        )
        return {(row["job_id"], row["kind"]) for row in cur.fetchall()}

    def record_alert(self, job_id: str, when: date, kind: str = "urgent") -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO alerts_sent (job_id, kind, sent_at) VALUES (?, ?, ?)",
            (job_id, kind, when.isoformat()),
        )
        self.conn.commit()

    # -- IMAP watermark ------------------------------------------------------

    def get_mail_state(self, folder: str) -> dict | None:
        cur = self.conn.execute(
            "SELECT uidvalidity, last_uid, last_run FROM mail_state WHERE folder = ?",
            (folder,),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def set_mail_state(
        self, folder: str, uidvalidity: int, last_uid: int, last_run: date | str | None
    ) -> None:
        if isinstance(last_run, date):
            last_run = last_run.isoformat()
        self.conn.execute(
            "INSERT INTO mail_state (folder, uidvalidity, last_uid, last_run) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(folder) DO UPDATE SET "
            "uidvalidity = excluded.uidvalidity, "
            # Within one UIDVALIDITY generation the watermark only ever moves
            # forward, so a partial run cannot cause messages to be
            # re-downloaded. Across a generation change the old UID is
            # meaningless and is replaced outright.
            "last_uid = CASE WHEN mail_state.uidvalidity = excluded.uidvalidity "
            "                THEN MAX(mail_state.last_uid, excluded.last_uid) "
            "                ELSE excluded.last_uid END, "
            "last_run = excluded.last_run",
            (folder, uidvalidity, last_uid, last_run),
        )
        self.conn.commit()

    # -- careers-page watermark ----------------------------------------------

    def get_watchlist_state(self, slug: str) -> dict | None:
        cur = self.conn.execute(
            "SELECT slug, url, content_hash, last_checked, last_changed, "
            "http_status, consecutive_errors, listing_count "
            "FROM watchlist_state WHERE slug = ?",
            (slug,),
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def all_watchlist_state(self) -> list[dict]:
        cur = self.conn.execute(
            "SELECT slug, url, content_hash, last_checked, last_changed, "
            "http_status, consecutive_errors, listing_count "
            "FROM watchlist_state ORDER BY slug"
        )
        return [dict(row) for row in cur.fetchall()]

    def set_watchlist_state(
        self,
        slug: str,
        *,
        url: str,
        content_hash: str,
        checked: date | str,
        changed: bool,
        http_status: int | None = None,
        error: bool = False,
        listing_count: int = 0,
    ) -> None:
        """Record one careers-page check.

        `changed` is decided by the caller, not inferred from the hash here:
        the FIRST sight of an employer has nothing to compare against, and
        reporting that as "changed" would make every newly-added employer fire
        a spurious "go look" on the run that introduces it.

        An errored check deliberately leaves content_hash alone. Overwriting a
        good hash with the hash of a 404 page would report "changed" twice --
        once when the site broke and again when it came back.
        """
        if isinstance(checked, date):
            checked = checked.isoformat()
        prior = self.get_watchlist_state(slug)
        last_changed = (prior or {}).get("last_changed")
        if changed and not error:
            last_changed = checked
        errors = ((prior or {}).get("consecutive_errors", 0) + 1) if error else 0
        if error and prior:
            content_hash = prior.get("content_hash", "") or content_hash
            listing_count = prior.get("listing_count", 0)

        self.conn.execute(
            "INSERT INTO watchlist_state (slug, url, content_hash, last_checked, "
            "last_changed, http_status, consecutive_errors, listing_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(slug) DO UPDATE SET "
            "url = excluded.url, "
            "content_hash = excluded.content_hash, "
            "last_checked = excluded.last_checked, "
            "last_changed = excluded.last_changed, "
            "http_status = excluded.http_status, "
            "consecutive_errors = excluded.consecutive_errors, "
            "listing_count = excluded.listing_count",
            (slug, url, content_hash, checked, last_changed, http_status,
             errors, listing_count),
        )
        self.conn.commit()

    # -- migration -----------------------------------------------------------

    def stale_norm_rows(self, current_version: int) -> list[Job]:
        cur = self.conn.execute(
            "SELECT * FROM jobs WHERE norm_version != ?", (current_version,)
        )
        return [row_to_job(r) for r in cur.fetchall()]

    def migrate_norms(self, current_version: int) -> int:
        """Re-normalise stale rows IN PLACE. Every `id` is preserved, so no
        hand-typed status or note is ever orphaned.

        This is the capability a content-hash primary key cannot provide:
        there, improving normalisation changes the key, forks the row, and
        strands the user's data against a row that no longer matches.
        """
        from src.normalise import (
            OFFSHORE,
            location_override,
            normalise_company,
            normalise_location,
            normalise_title,
        )

        stale = self.stale_norm_rows(current_version)
        for job in stale:
            city, state, bucket = normalise_location(job.location)
            # A migration may improve a value; it may never destroy one it
            # cannot recompute. src/ingest/adzuna.py normalises from the
            # STRUCTURED area array ("Australia, Victoria, Stonnington Area,
            # South Yarra") but stores the display name ("South Yarra,
            # Stonnington Area") in `location` -- so re-normalising from the
            # stored text alone loses the state. On the live store that
            # silently moved 180 rows from other_state to unknown, changing
            # their location score with no listing having changed.
            #
            # So an `unknown` result is treated as "could not recompute" and
            # the existing bucket stands. Any other result is an improvement
            # and is taken.
            if bucket == "unknown" and job.location_bucket not in ("", "unknown"):
                city, state, bucket = (
                    job.location_city, job.location_state, job.location_bucket
                )
            # The same loss, less visibly: the display text alone can name a
            # DIFFERENT state. "Ulverstone, Central Coast" is Tasmania in
            # Adzuna's area array and the NSW Central Coast as text, and the
            # v4 migration moved that casual job from other_state into the
            # digest. Measured over 662 Adzuna display names, 4 resolve to
            # another state as text (St Marys, Mitcham Area is SA; Griffith,
            # South Canberra is ACT; North Shore, Geelong is VIC). For an
            # Adzuna row a state change from text is not an improvement; a
            # fresh fetch, which reads the area array, still corrects it.
            elif ("adzuna" in (job.all_sources or job.source or "")
                    and job.location_state and state != job.location_state):
                city, state, bucket = (
                    job.location_city, job.location_state, job.location_bucket
                )
            # Then let the listing overrule the field, exactly as a fresh
            # parse does (normalise.resolve_location). After the guard above,
            # so the comparison is against the state the row really has.
            override = location_override(job.title, job.company, job.description)
            if override is not None and (
                (override[2] == OFFSHORE and bucket == "unknown")
                or (override[2] != OFFSHORE and override[1] and override[1] != state)
            ):
                city, state, bucket = override
            self.conn.execute(
                "UPDATE jobs SET company_norm = ?, title_norm = ?, "
                "location_city = ?, location_state = ?, location_bucket = ?, "
                "norm_version = ? WHERE id = ?",
                (
                    normalise_company(job.company),
                    normalise_title(job.title),
                    city,
                    state,
                    bucket,
                    current_version,
                    job.id,
                ),
            )
        self.conn.commit()
        return len(stale)

    def reclean_urls(self) -> int:
        """Re-run link cleaning over stored URLs. Returns the number changed.

        Same philosophy as migrate_norms(): when the cleaning rules improve,
        rows already in the store are brought up to the new rules in place
        rather than being left at whatever was correct the day they were
        written. Dedup never re-visits a stored url -- absorb() only fills an
        EMPTY one -- so without this a tracking parameter, or a credential
        like Adzuna's `utm_source=<app id>`, stays in the sheet forever.

        Idempotent, so it is safe to call on every run.
        """
        from src.parsers.links import clean

        changed = 0
        for row in self.conn.execute("SELECT id, url FROM jobs").fetchall():
            cleaned = clean(row["url"])
            if cleaned and cleaned != row["url"]:
                self.conn.execute(
                    "UPDATE jobs SET url = ? WHERE id = ?", (cleaned, row["id"])
                )
                changed += 1
        if changed:
            self.conn.commit()
        return changed

    def reclean_titles(self) -> int:
        """Cut a stored title back to its first line. Returns rows changed.

        LinkedIn's "X is hiring" mail wraps a whole card in one link, and the
        parser used to take all of it: "2026 Robotics Engineer Intern\n\n
        Anduril Industries · Sydney, NSW". 27 rows on 2026-09-19, none of
        which could match the same job from another source. The parser is
        fixed; this brings rows already stored up to it, exactly as
        reclean_urls does for urls. Idempotent.
        """
        from src.normalise import normalise_title

        changed = 0
        rows = self.conn.execute(
            "SELECT id, title FROM jobs WHERE title LIKE '%' || char(10) || '%'"
        ).fetchall()
        for row in rows:
            first = next(
                (ln.strip() for ln in row["title"].split("\n") if ln.strip()), ""
            )
            if not first or first == row["title"]:
                continue
            self.conn.execute(
                "UPDATE jobs SET title = ?, title_norm = ? WHERE id = ?",
                (first, normalise_title(first), row["id"]),
            )
            changed += 1
        if changed:
            self.conn.commit()
        return changed

    def _backfill(self, level_column: str, evidence_column: str, classify) -> int:
        """Classify rows one classifier has never seen. Returns rows written.

        "Never seen" is empty evidence: every classifier states a reason for
        every verdict, so a blank can only be the ALTER TABLE default on a row
        stored before that classifier existed. That makes this idempotent and
        safe to call every run. Rows classified under OLDER RULES are a
        different problem, and src/reclassify.py's.
        """
        rows = self.conn.execute(
            f"SELECT * FROM jobs WHERE {evidence_column} = ''"
        ).fetchall()
        for row in rows:
            job = row_to_job(row)
            result = classify(job)
            self.conn.execute(
                f"UPDATE jobs SET {level_column} = ?, {evidence_column} = ? "
                f"WHERE id = ?",
                (result.level, result.evidence, job.id),
            )
        if rows:
            self.conn.commit()
        return len(rows)

    def backfill_role_levels(self, classifier) -> int:
        """Without this the 435 rows stored before the role-level gate existed
        would sit at `unclear` forever, and the digest gate would hide all of
        them."""
        from src.rolelevel import classify_job

        return self._backfill(
            "role_level", "role_level_evidence",
            lambda job: classify_job(job, classifier),
        )

    def backfill_relevance(self, classifier) -> int:
        from src.relevance import classify_job

        return self._backfill(
            "relevance", "relevance_evidence",
            lambda job: classify_job(job, classifier),
        )

    def backfill_relocation(self, classifier) -> int:
        from src.relocation import classify_job

        return self._backfill(
            "relocation_support", "relocation_evidence",
            lambda job: classify_job(job, classifier),
        )

    def merge(self, keep: Job, drop: Job) -> None:
        """Fold the stored row `drop` into the stored row `keep`, then remove
        `drop`. For two rows better normalisation has shown to be one job.

        The listing's own fields fold exactly as they do when a fresh sighting
        lands on a stored row (dedupe.absorb): every source id, the earliest
        first_seen, the LATEST last_seen, the fuller description, a url or a
        deadline where `keep` had none. Taking them from `keep` alone made the
        survivor look as stale as its older half, and aging is keyed on
        last_seen.

        What I said about `drop` is carried over only where `keep` has
        nothing, so a merge can never discard something the user typed -- and
        a status travels WITH the day I said it. Without `status_date` a
        rescued `not yet` was held for ever (surfacing.is_held reads a missing
        date as "this year"), and a rescued `applied` could not be told from
        an answer to a later round.

        What I have been SHOWN follows the survivor too. `alerts_sent` is
        keyed on the job id, so a listing already in a digest, or already
        alerted on, would otherwise come back as never seen.
        """
        from src.dedupe import absorb

        absorb(keep, drop)

        rescued: dict[str, object] = {}
        if keep.status in ("", "new") and drop.status not in ("", "new"):
            keep.status, keep.status_date = drop.status, drop.status_date
            rescued["status"] = drop.status
            rescued["status_date"] = (
                drop.status_date.isoformat() if drop.status_date else None
            )
        if not keep.applied_date and drop.applied_date:
            keep.applied_date = drop.applied_date
            rescued["applied_date"] = drop.applied_date.isoformat()
        if not keep.notes and drop.notes:
            keep.notes = drop.notes
            rescued["notes"] = drop.notes

        self.update_computed(keep)
        self.conn.execute(
            "UPDATE jobs SET first_seen = ? WHERE id = ?", (
                keep.first_seen.isoformat() if keep.first_seen else None, keep.id
            )
        )
        if rescued:
            assignments = ", ".join(f"{c} = ?" for c in rescued)
            self.conn.execute(
                f"UPDATE jobs SET {assignments} WHERE id = ?",
                list(rescued.values()) + [keep.id],
            )
        # OR IGNORE: where both halves were shown, the survivor's record
        # stands and the duplicate's is dropped with it below.
        self.conn.execute(
            "UPDATE OR IGNORE alerts_sent SET job_id = ? WHERE job_id = ?",
            (keep.id, drop.id),
        )
        self.conn.execute("DELETE FROM alerts_sent WHERE job_id = ?", (drop.id,))
        self.delete(drop.id)
        self.conn.commit()
