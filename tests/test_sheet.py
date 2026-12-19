"""Sheet sync. No network: the worksheet is a fake that records writes.

The property under test throughout is the one docs/plan.md s7 calls critical --
a re-run must never clobber status, applied_date or notes.
"""

from datetime import date

import pytest

from src.models import Job
from src.sheet import HEADERS, SheetSync, job_row
from src.store import Store


class FakeWorksheet:
    """Records every write. Applies them, so round-trips are testable."""

    def __init__(self, grid=None):
        self.grid = [list(r) for r in (grid or [])]
        self.batch_updates: list[list[dict]] = []
        self.appended: list[list] = []
        self.frozen = None

    def get_all_values(self):
        return [list(r) for r in self.grid]

    def batch_update(self, updates, value_input_option=None):
        self.batch_updates.append(updates)
        for update in updates:
            row_number = int("".join(c for c in update["range"].split(":")[0] if c.isdigit()))
            values = update["values"][0]
            while len(self.grid) < row_number:
                self.grid.append([""] * len(HEADERS))
            self.grid[row_number - 1] = [str(v) for v in values]

    def append_rows(self, rows, value_input_option=None):
        self.appended.extend(rows)
        self.grid.extend([str(v) for v in row] for row in rows)

    def update(self, values, range_name=None, value_input_option=None):
        while len(self.grid) < 1:
            self.grid.append([])
        self.grid[0] = [str(v) for v in values[0]]

    def freeze(self, rows=0):
        self.frozen = rows


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "sheet.db")
    yield s
    s.close()


def _job(store, **kw) -> Job:
    base = dict(
        title="Engineering Intern", company="Arup", company_norm="arup",
        title_norm="engineering intern", location="Sydney",
        location_bucket="sydney_metro", source="adzuna", all_sources="adzuna",
        source_ids="adzuna:1", norm_version=1, first_seen=date(2026, 8, 1),
        last_seen=date(2026, 8, 1), score=0.72,
    )
    base.update(kw)
    job = Job(**base)
    store.insert(job)
    store.conn.commit()
    return job


def _sheet_with(store, *jobs) -> FakeWorksheet:
    return FakeWorksheet([list(HEADERS)] + [[str(v) for v in job_row(j)] for j in jobs])


class TestPush:
    def test_first_run_writes_the_header_and_appends(self, store):
        _job(store)
        sheet = FakeWorksheet()
        stats = SheetSync(sheet, store).push()

        assert stats.header_written is True
        assert sheet.grid[0] == list(HEADERS)
        assert stats.rows_appended == 1
        assert sheet.frozen == 1

    def test_existing_rows_are_updated_in_place_not_duplicated(self, store):
        job = _job(store)
        sheet = _sheet_with(store, job)

        job.score = 0.99
        store.update_computed(job)
        store.conn.commit()

        stats = SheetSync(sheet, store).push()
        assert stats.rows_appended == 0
        assert stats.rows_updated == 1
        assert len(sheet.grid) == 2
        assert sheet.grid[1][HEADERS.index("score")] == "0.99"

    def test_push_never_writes_user_columns_from_a_stale_job(self, store):
        """The core guarantee. The sheet's status must survive a push even
        when the in-memory Job still says 'new'."""
        job = _job(store)
        sheet = _sheet_with(store, job)
        sheet.grid[1][HEADERS.index("status")] = "applied"
        sheet.grid[1][HEADERS.index("notes")] = "rang the hiring manager"

        SheetSync(sheet, store).push()

        assert sheet.grid[1][HEADERS.index("status")] == "applied"
        assert sheet.grid[1][HEADERS.index("notes")] == "rang the hiring manager"

    def test_rows_are_never_deleted(self, store):
        job = _job(store)
        sheet = _sheet_with(store, job)
        sheet.grid.append(["hand-typed-id"] + [""] * (len(HEADERS) - 1))

        SheetSync(sheet, store).push()
        assert any(row[0] == "hand-typed-id" for row in sheet.grid)

    def test_order_is_stable_and_not_by_score(self, store):
        """Re-sorting on score moves rows under the user's finger between
        runs. Ranking is what a filter view is for."""
        old_low = _job(store, first_seen=date(2026, 7, 1), score=0.1, title="Old Low")
        new_high = _job(store, first_seen=date(2026, 8, 1), score=0.9,
                        title="New High", source_ids="adzuna:2")

        sheet = FakeWorksheet()
        SheetSync(sheet, store).push()

        titles = [row[HEADERS.index("title")] for row in sheet.grid[1:]]
        assert titles == ["Old Low", "New High"]
        assert old_low.score < new_high.score       # despite the score order

    def test_a_reordered_header_is_realigned_and_user_data_follows(self, store):
        """Writing new-order values against an old-order header is how a sync
        scrambles a spreadsheet."""
        job = _job(store)
        swapped = list(HEADERS)
        swapped[1], swapped[2] = swapped[2], swapped[1]
        row = [""] * len(HEADERS)
        row[0] = job.id
        row[swapped.index("status")] = "shortlisted"
        row[swapped.index("notes")] = "keep me"
        sheet = FakeWorksheet([swapped, row])

        stats = SheetSync(sheet, store).push()

        assert stats.header_written is True
        assert sheet.grid[0] == list(HEADERS)
        assert sheet.grid[1][HEADERS.index("status")] == "shortlisted"
        assert sheet.grid[1][HEADERS.index("notes")] == "keep me"

    def test_description_is_not_a_column(self):
        # Unreadable on a phone, which is the only device this exists for.
        assert "description" not in HEADERS


class TestPull:
    def test_user_edits_land_in_sqlite(self, store):
        job = _job(store)
        sheet = _sheet_with(store, job)
        sheet.grid[1][HEADERS.index("status")] = "applied"
        sheet.grid[1][HEADERS.index("applied_date")] = "2026-08-05"
        sheet.grid[1][HEADERS.index("notes")] = "referred by Sam"

        stats = SheetSync(sheet, store).pull()

        assert stats.pulled == 1
        stored = store.get(job.id)
        assert stored.status == "applied"
        assert stored.applied_date == date(2026, 8, 5)
        assert stored.notes == "referred by Sam"

    def test_an_unrecognised_status_is_rejected_on_both_sides(self, store):
        job = _job(store)
        sheet = _sheet_with(store, job)
        sheet.grid[1][HEADERS.index("status")] = "maybe???"
        sheet.grid[1][HEADERS.index("notes")] = "this part is fine"

        stats = SheetSync(sheet, store).pull()

        assert stats.invalid_statuses
        assert store.get(job.id).status == "new"
        # The valid part of the same row still goes through.
        assert store.get(job.id).notes == "this part is fine"

    def test_unknown_ids_are_reported_never_written(self, store):
        _job(store)
        sheet = FakeWorksheet([list(HEADERS), ["not-a-real-id"] + [""] * (len(HEADERS) - 1)])

        stats = SheetSync(sheet, store).pull()
        assert stats.unknown_ids == ["not-a-real-id"]

    def test_pull_does_not_touch_computed_columns(self, store):
        job = _job(store, score=0.72)
        sheet = _sheet_with(store, job)
        sheet.grid[1][HEADERS.index("score")] = "999"
        sheet.grid[1][HEADERS.index("title")] = "Vandalised Title"

        SheetSync(sheet, store).pull()

        stored = store.get(job.id)
        assert stored.score == 0.72
        assert stored.title == "Engineering Intern"

    def test_empty_cells_do_not_clear_stored_values(self, store):
        job = _job(store)
        store.set_user_columns(job.id, status="applied", notes="mine")
        store.conn.commit()
        sheet = _sheet_with(store, job)      # built from the pre-edit job: blanks

        SheetSync(sheet, store).pull()

        assert store.get(job.id).status == "applied"
        assert store.get(job.id).notes == "mine"

    def test_a_sqlite_edit_is_not_reverted_by_a_default_sheet_cell(self, store):
        """The design notes document marking a job with the sqlite3 CLI. The sheet row
        still reads 'new' afterwards; acting on that would silently undo it."""
        job = _job(store)
        sheet = _sheet_with(store, job)
        assert sheet.grid[1][HEADERS.index("status")] == "new"

        store.set_user_columns(job.id, status="applied")
        store.conn.commit()

        SheetSync(sheet, store).sync()

        assert store.get(job.id).status == "applied"
        # ...and the sheet is brought back into line on the way out.
        assert sheet.grid[1][HEADERS.index("status")] == "applied"

    def test_a_deliberate_status_still_wins(self, store):
        job = _job(store)
        store.set_user_columns(job.id, status="applied")
        store.conn.commit()
        sheet = _sheet_with(store, job)
        sheet.grid[1][HEADERS.index("status")] = "rejected"

        SheetSync(sheet, store).pull()
        assert store.get(job.id).status == "rejected"


class TestOrdering:
    def test_pull_runs_before_push(self, store):
        """A status typed at 8am must survive a 9am ingest. push-then-pull
        overwrites it and then reads back what it just wrote."""
        job = _job(store)
        sheet = _sheet_with(store, job)
        sheet.grid[1][HEADERS.index("status")] = "shortlisted"

        SheetSync(sheet, store).sync()

        assert store.get(job.id).status == "shortlisted"
        assert sheet.grid[1][HEADERS.index("status")] == "shortlisted"

    def test_a_full_cycle_is_idempotent(self, store):
        job = _job(store)
        sheet = FakeWorksheet()
        SheetSync(sheet, store).sync()
        first = [list(r) for r in sheet.grid]

        SheetSync(sheet, store).sync()
        assert sheet.grid == first
        assert len(sheet.grid) == 2, "a second sync must not duplicate the row"
        assert store.get(job.id).status == "new"


class TestDryRun:
    def test_nothing_is_written_anywhere(self, store):
        job = _job(store)
        sheet = _sheet_with(store, job)
        sheet.grid[1][HEADERS.index("status")] = "applied"

        stats = SheetSync(sheet, store, dry_run=True).sync()

        assert sheet.batch_updates == []
        assert sheet.appended == []
        assert store.get(job.id).status == "new"
        assert stats.pulled == 1              # still reported
        assert stats.changes

    def test_reports_what_would_change(self, store):
        _job(store)
        stats = SheetSync(FakeWorksheet(), store, dry_run=True).push()
        assert stats.rows_appended == 1


# -- the ranked phone tab -----------------------------------------------------

class FakeTopWorksheet(FakeWorksheet):
    """The ranked tab is rewritten whole, so it needs clear() and a multi-row
    update(), neither of which the `jobs` fake exercises."""

    def __init__(self, grid=None):
        super().__init__(grid)
        self.cleared = 0

    def clear(self):
        self.cleared += 1
        self.grid = []

    def update(self, values, range_name=None, value_input_option=None):
        self.grid = [[str(v) for v in row] for row in values]


#: The day after _job()'s first_seen/last_seen. The tab shows what is live
#: TODAY, so a test that lets the wall clock decide that rots as it ages.
TOP_TODAY = date(2026, 8, 2)


def _config(**over):
    from src.config import Config

    base = {"sheets": {"top_limit": 60}}
    base["sheets"].update(over)
    return Config(base)


def _surfaced(store, **kw):
    """A job that passes all three gates, so it belongs on the ranked tab."""
    base = dict(eligibility_verdict="open", role_level="student",
                relevance="relevant", status="new")
    base.update(kw)
    return _job(store, **base)


class TestTopView:
    def test_it_ranks_by_deadline_then_score(self, store):
        from src.sheet import TopView

        far = _surfaced(store, source_ids="a:1", score=99.0,
                        closing_date=date(2026, 12, 1))
        soon = _surfaced(store, source_ids="a:2", score=10.0,
                         closing_date=date(2026, 8, 20))
        undated_high = _surfaced(store, source_ids="a:3", score=80.0)
        undated_low = _surfaced(store, source_ids="a:4", score=20.0)

        view = TopView(FakeTopWorksheet(), store, _config(), today=TOP_TODAY, dry_run=True)
        assert [j.id for j in view.rows()] == [
            soon.id, far.id, undated_high.id, undated_low.id
        ]

    def test_a_missing_deadline_sorts_after_every_real_one(self, store):
        """Not 'closes never' and not 'closes today' -- absent."""
        from src.sheet import TopView

        undated = _surfaced(store, source_ids="a:1", score=99.0)
        dated = _surfaced(store, source_ids="a:2", score=1.0,
                          closing_date=date(2027, 1, 1))
        view = TopView(FakeTopWorksheet(), store, _config(), today=TOP_TODAY, dry_run=True)
        assert [j.id for j in view.rows()] == [dated.id, undated.id]

    def test_only_rows_that_pass_all_three_gates_appear(self, store):
        from src.sheet import TopView

        good = _surfaced(store, source_ids="a:1")
        _job(store, source_ids="a:2", eligibility_verdict="open",
             role_level="professional", relevance="relevant")     # not a student role
        _job(store, source_ids="a:3", eligibility_verdict="graduates_only",
             role_level="student", relevance="relevant")          # wrong year
        _job(store, source_ids="a:4", eligibility_verdict="open",
             role_level="student", relevance="off_topic")         # wrong field

        view = TopView(FakeTopWorksheet(), store, _config(), today=TOP_TODAY, dry_run=True)
        assert [j.id for j in view.rows()] == [good.id]

    def test_acted_on_listings_drop_off(self, store):
        """The tab is a reading list, so what you have declined leaves it.
        `applied` stays -- it is still live until you hear back."""
        from src.sheet import TopView

        kept = _surfaced(store, source_ids="a:1", status="applied")
        _surfaced(store, source_ids="a:2", status="not_interested")
        _surfaced(store, source_ids="a:3", status="rejected")

        view = TopView(FakeTopWorksheet(), store, _config(), today=TOP_TODAY, dry_run=True)
        assert [j.id for j in view.rows()] == [kept.id]

    def test_a_rejection_only_hides_the_round_it_was_for(self, store):
        """`rejected` answers a round (surfacing.is_answered). The tab used to
        test the status alone, so a position that opened again stayed off
        it. `skip` is still for good."""
        from src.sheet import TopView

        reopened = _surfaced(store, source_ids="a:1", status="rejected",
                             status_date=date(2026, 6, 1),
                             round_started=date(2026, 7, 30))
        _surfaced(store, source_ids="a:2", status="rejected",
                  status_date=date(2026, 7, 31), round_started=date(2026, 7, 30))
        _surfaced(store, source_ids="a:3", status="not_interested",
                  status_date=date(2026, 6, 1), round_started=date(2026, 7, 30))

        view = TopView(FakeTopWorksheet(), store, _config(), today=TOP_TODAY, dry_run=True)
        assert [j.id for j in view.rows()] == [reopened.id]

    def test_it_is_capped(self, store):
        from src.sheet import TopView

        for i in range(10):
            _surfaced(store, source_ids=f"a:{i}", score=float(i))
        view = TopView(FakeTopWorksheet(), store, _config(top_limit=3), today=TOP_TODAY,
                       dry_run=True)
        assert len(view.rows()) == 3

    def test_the_sheet_is_cleared_so_a_shrinking_list_leaves_nothing_behind(
        self, store
    ):
        """Stale rows from a longer previous run would read as current."""
        from src.sheet import TOP_HEADERS, TopView

        _surfaced(store, source_ids="a:1")
        worksheet = FakeTopWorksheet([["old"] * len(TOP_HEADERS)] * 40)
        TopView(worksheet, store, _config(), today=TOP_TODAY).write()

        assert worksheet.cleared == 1
        assert len(worksheet.grid) == 3          # note + header + one listing
        assert worksheet.grid[1] == list(TOP_HEADERS)
        assert "READ ONLY" in worksheet.grid[0][0]

    def test_a_dry_run_writes_nothing(self, store):
        from src.sheet import TopView

        _surfaced(store, source_ids="a:1")
        worksheet = FakeTopWorksheet()
        stats = TopView(worksheet, store, _config(), today=TOP_TODAY, dry_run=True).write()
        assert worksheet.cleared == 0
        assert worksheet.grid == []
        assert stats.rows_updated == 1

    def test_it_never_reads_the_tab_back(self, store):
        """The whole reason it is safe to re-sort. If this tab were ever a
        source of user edits, re-sorting it would move rows under the user's
        finger -- the exact failure `jobs` avoids by never sorting."""
        from src.sheet import TopView

        _surfaced(store, source_ids="a:1", status="applied")

        class Explodes(FakeTopWorksheet):
            def get_all_values(self):
                raise AssertionError("the ranked tab must never be read back")

        TopView(Explodes(), store, _config(), today=TOP_TODAY).write()

    def test_the_phone_columns_stay_narrow_and_lead_with_the_title(self):
        from src.sheet import TOP_HEADERS

        assert TOP_HEADERS[0] == "title"
        assert len(TOP_HEADERS) <= 10
        assert TOP_HEADERS[-1] == "id"      # present for mark.py, last on screen


class TestOpenNamed:
    """A bare `except Exception` read every transient API or auth error as
    "the tab does not exist" and answered it by CREATING one -- which either
    duplicates the tab or fails with a second, less relevant error. Either
    way the real error is the one the reader never sees."""

    class FakeSpreadsheet:
        def __init__(self, raises):
            self.raises = raises
            self.added = []

        def worksheet(self, title):
            if self.raises is not None:
                raise self.raises
            return f"existing:{title}"

        def add_worksheet(self, title, rows, cols):
            self.added.append((title, rows, cols))
            return f"created:{title}"

    def test_a_missing_tab_is_created(self):
        from gspread.exceptions import WorksheetNotFound

        from src.sheet import open_named

        book = self.FakeSpreadsheet(WorksheetNotFound("top"))
        assert open_named(book, "top", cols=10) == "created:top"
        assert book.added == [("top", 1000, 10)]

    def test_an_existing_tab_is_returned_untouched(self):
        from src.sheet import open_named

        book = self.FakeSpreadsheet(None)
        assert open_named(book, "jobs", cols=31) == "existing:jobs"
        assert book.added == []

    def test_a_transient_api_error_is_raised_not_answered_with_a_new_tab(self):
        from src.sheet import open_named

        book = self.FakeSpreadsheet(TimeoutError("upstream took too long"))
        with pytest.raises(TimeoutError):
            open_named(book, "jobs", cols=31)
        assert book.added == [], "a timeout must never create a second tab"


class TestTopViewShowsOnlyWhatIsLive:
    """On 2026-09-19 this tab was 60 closed listings out of 60: it sorts by
    deadline ascending and admitted expired rows, so the longest-closed came
    first. No test had ever built a row with a deadline in the past."""

    def test_expired_and_stale_rows_are_left_off(self, store):
        from src.sheet import TopView

        live = _surfaced(store, source_ids="a:1", closing_date=date(2026, 8, 20))
        _surfaced(store, source_ids="a:2", closing_date=date(2026, 7, 1))
        _surfaced(store, source_ids="a:3", last_seen=date(2026, 5, 1))
        undated = _surfaced(store, source_ids="a:4")

        view = TopView(FakeTopWorksheet(), store, _config(), today=TOP_TODAY,
                       dry_run=True)
        assert [j.id for j in view.rows()] == [live.id, undated.id]

    def test_closing_today_still_shows(self, store):
        from src.sheet import TopView

        job = _surfaced(store, source_ids="a:1", closing_date=TOP_TODAY)
        view = TopView(FakeTopWorksheet(), store, _config(), today=TOP_TODAY,
                       dry_run=True)
        assert [j.id for j in view.rows()] == [job.id]


def test_the_summary_lists_every_valid_status(capsys):
    """It printed a hand-written list that predated `not_yet`, so the one
    message explaining a rejected status left out a status that is valid."""
    from src.report import print_sheet_summary
    from src.sheet import SyncStats
    from src.store import VALID_STATUSES

    print_sheet_summary(SyncStats(invalid_statuses=["abc: 'maybe'"]))
    out = capsys.readouterr().out
    for status in VALID_STATUSES:
        assert status in out
