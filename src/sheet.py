"""Google Sheet projection.

PLAN.md s7 made the sheet the store. This build inverts that: SQLite is the
source of truth and the sheet is a projection of it, with exactly one
exception -- the three columns the user types into.

The inversion is what makes the "must never clobber" rule structural rather
than a matter of care. In the original design, the same Sheets API write that
refreshed a score also carried the user's `status` cell, so not clobbering it
meant getting every write path right, forever. Here the pipeline physically
cannot write those columns (they are excluded from store.COMPUTED_COLUMNS),
and the only code that can is store.set_user_columns(), called from exactly
one place: pull(), below.

Order is load-bearing: PULL THEN PUSH.

    A status typed on a phone at 8am, an ingest at 9am.
      pull -> push:  the 8am edit lands in SQLite, then is written back out.
      push -> pull:  the 8am edit is overwritten with the stale computed row,
                     and then read back as though the user had typed it.

The second one is silent and unrecoverable, which is why pull() runs first
even though it is the less obvious order.

"The sheet wins" needs one qualification, because the sheet is no longer the
only place he marks a job: src/marks.py writes what he sends from the digest
email, and tools/mark.py what he types in the terminal. Both change SQLite
while the sheet still shows the value the LAST push put there -- and read
naively, that stale echo looks like a deliberate edit and reverts the mark on
the next sync. So the push records what it wrote (store.sheet_mirror), and
pull() treats a cell equal to that record as "unchanged", not as an opinion.
Only a cell that differs from what we wrote is his.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from src.config import Config, MissingSecret
from src.models import Job
from src.store import VALID_STATUSES, Store

SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)

#: (column header, Job attribute). Order is the sheet's column order.
#:
#: `description` is deliberately absent -- it is a snippet of marketing prose
#: that makes every row unreadable on a phone, which is the only device this
#: sheet exists to be read on. The url column is the link to the real thing.
COLUMNS: tuple[tuple[str, str], ...] = (
    ("id", "id"),
    ("score", "score"),
    ("title", "title"),
    ("company", "company"),
    ("location", "location"),
    ("role_level", "role_level"),
    ("relevance", "relevance"),
    ("eligibility", "eligibility_verdict"),
    ("confidence", "eligibility_confidence"),
    ("eligibility_evidence", "eligibility_evidence"),
    ("role_level_evidence", "role_level_evidence"),
    ("relevance_evidence", "relevance_evidence"),
    ("relocation_support", "relocation_support"),
    ("relocation_evidence", "relocation_evidence"),
    ("closing_date", "closing_date"),
    ("score_reason", "score_reason"),
    ("url", "url"),
    ("source", "source"),
    ("all_sources", "all_sources"),
    ("posted_date", "posted_date"),
    ("first_seen", "first_seen"),
    ("last_seen", "last_seen"),
    ("salary_min", "salary_min"),
    ("salary_max", "salary_max"),
    ("salary_period", "salary_period"),
    ("salary_is_estimated", "salary_is_estimated"),
    ("full_description_seen", "description_is_complete"),
    ("citizenship_required", "citizenship_required"),
    # --- user-owned. Read FROM the sheet, never computed. ---
    ("status", "status"),
    ("applied_date", "applied_date"),
    ("notes", "notes"),
)

HEADERS = tuple(header for header, _ in COLUMNS)
USER_HEADERS = ("status", "applied_date", "notes")
COMPUTED_HEADERS = tuple(h for h in HEADERS if h not in USER_HEADERS)

ID_COLUMN = 0

#: The phone view. 31 columns is a spreadsheet; on a phone it is a horizontal
#: scroll where the title has left the screen by the time you reach the score.
#: This is the same data, ranked, cut to what answers "is this worth a tap".
#:
#: `id` is last, not first: it earns its place only for tools/mark.py, and on
#: a phone the first column is the one you can actually read without scrolling.
TOP_COLUMNS: tuple[tuple[str, str], ...] = (
    ("title", "title"),
    ("company", "company"),
    ("location", "location"),
    # Right next to location, because for anything outside Sydney the two only
    # mean something together: "Perth" and "Perth, flights + accommodation"
    # are completely different propositions.
    ("relocation", "relocation_support"),
    ("closes", "closing_date"),
    ("eligibility", "eligibility_verdict"),
    ("score", "score"),
    ("status", "status"),
    ("url", "url"),
    ("id", "id"),
)
TOP_HEADERS = tuple(header for header, _ in TOP_COLUMNS)


@dataclass
class SyncStats:
    rows_appended: int = 0
    rows_updated: int = 0
    pulled: int = 0
    changes: list[str] = field(default_factory=list)
    unknown_ids: list[str] = field(default_factory=list)
    invalid_statuses: list[str] = field(default_factory=list)
    header_written: bool = False
    dry_run: bool = False
    errors: list[str] = field(default_factory=list)


def _cell(value: Any) -> Any:
    """Render a Job attribute for a sheet cell."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else ""
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return round(value, 2)
    return value


def job_row(job: Job) -> list[Any]:
    return [_cell(getattr(job, attr)) for _, attr in COLUMNS]


def open_spreadsheet(config: Config):
    """Authorise and return the spreadsheet. Imports gspread lazily.

    Note the scope: `spreadsheets` only. gspread's open_by_key() talks solely
    to the Sheets API, so the Drive API does NOT need to be enabled on the
    project -- Drive is only required for opening a sheet by name or listing
    them.
    """
    import gspread                                    # noqa: PLC0415
    from google.oauth2.service_account import Credentials  # noqa: PLC0415

    sheet_id = Config.secret("SHEET_ID")
    credentials_path = Config.secret("GOOGLE_SHEETS_CREDENTIALS", required=False) \
        or "./service-account.json"

    try:
        creds = Credentials.from_service_account_file(
            credentials_path, scopes=list(SCOPES)
        )
    except FileNotFoundError as exc:
        raise MissingSecret(
            f"service account key not found at {credentials_path}. "
            "Download it from the Google Cloud console and chmod 600 it."
        ) from exc

    return gspread.authorize(creds).open_by_key(sheet_id)


def open_named(spreadsheet, title: str, *, cols: int):
    """The tab, created on first sight.

    Catches WorksheetNotFound and nothing else. A bare `except Exception`
    read every transient API or auth error as "the tab does not exist" and
    answered it by CREATING one -- which either duplicates the tab or fails
    with a second, less relevant error, both of which hide the real one.
    """
    try:
        from gspread.exceptions import WorksheetNotFound
    except ImportError:                     # pragma: no cover - gspread is a dep
        WorksheetNotFound = Exception
    try:
        return spreadsheet.worksheet(title)
    except WorksheetNotFound:
        # First run: the tab does not exist yet.
        return spreadsheet.add_worksheet(title=title, rows=1000, cols=cols)


def open_worksheet(config: Config):
    """Authorise and return the worksheet. Imports gspread lazily.

    Note the scope: `spreadsheets` only. gspread's open_by_key() talks solely
    to the Sheets API, so the Drive API does NOT need to be enabled on the
    project -- Drive is only required for opening a sheet by name or listing
    them. PLAN.md s12 lists enabling Drive as outstanding; it is not a
    blocker for this path.
    """
    spreadsheet = open_spreadsheet(config)
    title = config.get("sheets.worksheet", "jobs")
    return open_named(spreadsheet, title, cols=len(HEADERS))


class SheetSync:
    """Two-direction sync between SQLite and one worksheet."""

    def __init__(self, worksheet, store: Store, *, dry_run: bool = False):
        self.worksheet = worksheet
        self.store = store
        self.dry_run = dry_run
        self.stats = SyncStats(dry_run=dry_run)
        self._grid: list[list[str]] | None = None

    # -- reading the sheet ---------------------------------------------------

    def _read(self) -> list[list[str]]:
        if self._grid is None:
            self._grid = [list(row) for row in self.worksheet.get_all_values()]
        return self._grid

    def _header_index(self, grid: list[list[str]]) -> dict[str, int]:
        if not grid:
            return {}
        return {name.strip(): i for i, name in enumerate(grid[0]) if name.strip()}

    # -- pull ----------------------------------------------------------------

    def pull(self) -> SyncStats:
        """Copy user-typed columns from the sheet into SQLite.

        Runs BEFORE push. See the module docstring.
        """
        grid = self._read()
        index = self._header_index(grid)
        if "id" not in index:
            return self.stats

        known = {job.id: job for job in self.store.all_jobs()}
        mirror = self.store.get_sheet_mirror()

        for row in grid[1:]:
            job_id = self._value(row, index, "id")
            if not job_id:
                continue
            job = known.get(job_id)
            if job is None:
                # Hand-added row, or an id orphaned by store.merge(). Never
                # deleted, never written to -- just reported.
                self.stats.unknown_ids.append(job_id)
                continue

            changes = self._changes(row, index, job, mirror.get(job_id))
            if not changes:
                continue

            self.stats.pulled += 1
            self.stats.changes.append(
                f"{job.company or '?'} — {job.title[:40]}: "
                + ", ".join(f"{k}={v!r}" for k, v in changes.items())
            )
            if not self.dry_run:
                self.store.set_user_columns(job_id, **changes)

        if not self.dry_run and self.stats.pulled:
            self.store.conn.commit()
        return self.stats

    def _changes(self, row, index, job: Job, mirror: dict | None = None) -> dict[str, str]:
        """What the sheet says that SQLite does not. Empty dict = nothing to do.

        An empty cell is "no opinion", not "clear this field" -- and so is a
        status of `new`. That second rule exists because the sheet is not the
        only way to mark a job: README documents

            sqlite3 data/jobs.db "UPDATE jobs SET status='applied' WHERE ..."

        and a row already sitting in the sheet still reads `new` afterwards.
        Treating that as an instruction would revert the edit on the next
        sync, silently. `new` is the default rather than a destination anyone
        deliberately chooses, so declining to act on it costs nothing: the way
        to say "I looked and I am out" is `not_interested`.

        `mirror` is what the last push wrote for this row. A cell still equal
        to it is our own echo, whatever SQLite now says -- see the module
        docstring. Rows the push has never recorded fall back to the rules
        above, which is how every row behaved before the mirror existed.
        """
        changes: dict[str, str] = {}
        mirror = mirror or {}

        status = self._value(row, index, "status")
        if status and status not in VALID_STATUSES:
            # A human typed something into the cell. Reject it rather than
            # storing an enum the rest of the system will silently
            # mis-handle, and leave BOTH sides untouched.
            self.stats.invalid_statuses.append(f"{job.id}: {status!r}")
        elif status == "new" and job.status != "new":
            pass                                    # see the docstring
        elif status == mirror.get("status"):
            pass                                    # our echo, not his edit
        elif status and status != job.status:
            changes["status"] = status

        applied = self._value(row, index, "applied_date")
        stored_applied = job.applied_date.isoformat() if job.applied_date else ""
        if applied and applied != stored_applied and applied != mirror.get("applied_date"):
            changes["applied_date"] = applied

        notes = self._value(row, index, "notes")
        if notes and notes != (job.notes or "") and notes != mirror.get("notes"):
            changes["notes"] = notes

        return changes

    @staticmethod
    def _value(row: list[str], index: dict[str, int], header: str) -> str:
        position = index.get(header)
        if position is None or position >= len(row):
            return ""
        return (row[position] or "").strip()

    # -- push ----------------------------------------------------------------

    def push(self) -> SyncStats:
        """Write computed columns for every stored job.

        Existing rows are updated in place by id; new rows are appended at the
        bottom. Rows are never deleted and never re-sorted -- see _ordered().
        """
        grid = self._read()
        # `index` maps the header names ALREADY in the sheet to their current
        # positions. Rows are written back in HEADERS order, so when the two
        # disagree -- a column added here, or the user having dragged one --
        # user values must be read through the OLD index and written through
        # the NEW one, and the header row realigned. Writing new-order values
        # against an old-order header is how a sync scrambles a spreadsheet.
        index = self._header_index(grid)

        if not grid or not grid[0] or list(grid[0]) != list(HEADERS):
            self._write_header()
            if not grid:
                grid = [list(HEADERS)]

        row_of: dict[str, int] = {}
        for offset, row in enumerate(grid[1:], start=2):   # 1-based, past header
            job_id = self._value(row, index, "id")
            if job_id:
                row_of[job_id] = offset

        updates: list[dict] = []
        appends: list[list[Any]] = []
        mirror = self.store.get_sheet_mirror()
        written: dict[str, dict[str, str]] = {}

        for job in self._ordered():
            values = job_row(job)
            existing = row_of.get(job.id)
            if existing is None:
                appends.append(values)
            else:
                # Push must not write user columns back from a stale in-memory
                # Job, so whatever the sheet says wins -- except where the
                # sheet says nothing, or says only what we last wrote. See
                # _user_cell().
                last = mirror.get(job.id) or {}
                for header in USER_HEADERS:
                    position = HEADERS.index(header)
                    values[position] = self._user_cell(
                        header, self._value(grid[existing - 1], index, header), job,
                        last.get(header),
                    )
                updates.append({
                    "range": f"A{existing}:{_column_letter(len(HEADERS))}{existing}",
                    "values": [values],
                })
            written[job.id] = {
                h: str(values[HEADERS.index(h)] or "") for h in USER_HEADERS
            }

        self.stats.rows_updated = len(updates)
        self.stats.rows_appended = len(appends)

        if self.dry_run:
            return self.stats

        if updates:
            self.worksheet.batch_update(updates, value_input_option="RAW")
        if appends:
            self.worksheet.append_rows(appends, value_input_option="RAW")
        # Only after the writes landed: a mirror of a push that failed would
        # make the next pull discard whatever he typed in the meantime.
        self.store.set_sheet_mirror(written)
        return self.stats

    @staticmethod
    def _user_cell(header: str, sheet_value: str, job: Job,
                   last_written: str | None = None) -> Any:
        """Reconcile one user-owned cell on the way out.

        The sheet is authoritative for these columns, so a value there is
        kept as-is. The exception is the mirror of the rule in _changes(): a
        blank cell, or a status of `new`, is "no opinion" rather than an
        instruction. When SQLite holds a real value against one of those --
        which is what a `sqlite3 UPDATE` from the README produces -- the
        store's value is written out, so the two sides converge instead of
        disagreeing forever.

        `last_written` is what the previous push put in this cell. A cell
        still holding it carries no opinion either: SQLite has moved on (an
        email mark, tools/mark.py) and the sheet is simply behind.

        pull() has already run by this point, so `job` carries anything the
        user typed into the sheet this cycle.
        """
        stored = _cell(getattr(job, header))
        if sheet_value and sheet_value == last_written:
            return stored if header == "status" else (stored or "")
        if sheet_value and not (header == "status" and sheet_value == "new"):
            return sheet_value
        if header == "status" and stored == "new":
            return sheet_value or "new"
        return stored or sheet_value

    def _ordered(self) -> list[Job]:
        """Stable order: first_seen, then id.

        NOT score. Re-sorting on score would move rows under the user's finger
        between runs -- they open the sheet on a phone, start typing into row
        14, and row 14 is a different job than it was yesterday. Ranking is
        what a sheet filter view is for, including the "2028 watchlist" view
        from PLAN.md s8.1.
        """
        return sorted(
            self.store.all_jobs(),
            key=lambda j: (j.first_seen or date.max, j.id),
        )

    def _write_header(self) -> None:
        self.stats.header_written = True
        if self.dry_run:
            return
        self.worksheet.update(
            [list(HEADERS)],
            f"A1:{_column_letter(len(HEADERS))}1",
            value_input_option="RAW",
        )
        try:
            self.worksheet.freeze(rows=1)
        except Exception as exc:                       # cosmetic only
            self.stats.errors.append(f"could not freeze header: {exc}")

    # -- both ----------------------------------------------------------------

    def sync(self) -> SyncStats:
        self.pull()
        self._grid = None          # pull may have changed what push should see
        self.push()
        return self.stats


class TopView:
    """A ranked, phone-sized second tab.

    The `jobs` tab deliberately never re-sorts -- see SheetSync._ordered(): a
    row that moves between runs is a row you start typing a status into and
    get the wrong job. That rule is what makes `jobs` safe to edit and
    unpleasant to read, since the interesting listing is at row 600 by
    first_seen.

    So ranking goes somewhere else rather than being traded against that.
    This tab is a pure projection, rewritten top to bottom every sync, and
    nothing here is ever read back -- which is exactly why it is free to
    re-sort. `status` is shown so you can see what you have already actioned,
    but it is display only; typing here would be typing into a cell that the
    next sync overwrites, so the header row says so.

    Everything on it has passed all three gates, so it is the digest's
    reading list, kept between digests.
    """

    NOTE = ("READ ONLY — rebuilt every sync. Edit status on the `jobs` tab "
            "(match on id) or with tools/mark.py.")

    def __init__(self, worksheet, store: Store, config, *, dry_run: bool = False,
                 today: date | None = None):
        self.worksheet = worksheet
        self.store = store
        self.config = config
        self.dry_run = dry_run
        self.today = today
        self.stats = SyncStats(dry_run=dry_run)

    def rows(self, today: date | None = None) -> list[Job]:
        # The digest's own predicate, from the one place it is defined.
        from src.surfacing import hide_after_days, is_held, is_live   # noqa: PLC0415

        today = today or self.today or date.today()
        hide_after = hide_after_days(self.config)
        limit = int(self.config.get("sheets.top_limit", 60))
        # `is_live`, not `is_surfaced`. The sort below is deadline-ascending,
        # so with expired rows admitted the LONGEST-closed listing came first:
        # on 2026-09-19 this tab was 60 closed listings out of 60.
        jobs = [
            j for j in self.store.all_jobs()
            if is_live(j, today, hide_after)
            and j.status not in ("rejected", "not_interested")
            and not is_held(j, today)
        ]
        # Deadline first, then score -- the digest's order (PLAN.md s9), for
        # the same reason: a deadline outranks a better role closing next
        # month. Anything without a stated closing date sorts after everything
        # that has one, rather than being treated as "closes never".
        jobs.sort(key=lambda j: (j.closing_date or date.max, -j.score))
        return jobs[:limit]

    def write(self) -> SyncStats:
        jobs = self.rows()
        self.stats.rows_updated = len(jobs)
        if self.dry_run:
            return self.stats

        values = [[self.NOTE] + [""] * (len(TOP_HEADERS) - 1),
                  list(TOP_HEADERS)]
        values += [
            [_cell(getattr(job, attr)) for _, attr in TOP_COLUMNS] for job in jobs
        ]

        # Clear first: this tab shrinks as well as grows, and leftover rows
        # from a longer previous run would read as current listings.
        self.worksheet.clear()
        self.worksheet.update(
            values, f"A1:{_column_letter(len(TOP_HEADERS))}{len(values)}",
            value_input_option="RAW",
        )
        try:
            self.worksheet.freeze(rows=2)
        except Exception as exc:                       # cosmetic only
            self.stats.errors.append(f"could not freeze header: {exc}")
        return self.stats


def _column_letter(count: int) -> str:
    letters = ""
    while count:
        count, remainder = divmod(count - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters
