"""Marking a listing from the digest email (src/marks.py, src/ingest/marks.py).

I read only the emails, so the emails have to carry the decision back.
Three properties matter: a reply that quotes the whole digest must not mark
anything the quote contains; nobody but me can mark; and a mark set by
email must survive the next sheet sync.
"""

import html
import re
from datetime import date

import pytest

from src import marks
from src.config import Config
from src.digest import Digest, Entry, Section, render_html, render_text, urgent_message, UrgentAlert
from src.ingest import marks as marks_ingest
from src.models import Job
from src.sheet import HEADERS, SheetSync, job_row
from src.store import Store

TODAY = date(2026, 9, 25)
ME = "aj@example.com"
BOT = "bot@example.com"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "marks.db")
    yield s
    s.close()


def add(store, **kw) -> Job:
    base = dict(
        title="Engineering Intern", company="Arup", company_norm="arup",
        title_norm="engineering intern", location="Sydney",
        location_bucket="sydney_metro", source="adzuna", all_sources="adzuna",
        source_ids=f"adzuna:{id(kw)}", norm_version=1, first_seen=TODAY,
        last_seen=TODAY, score=50.0, eligibility_verdict="unknown",
        url="https://example.com/job", role_level="student",
        relevance="relevant",
    )
    base.update(kw)
    job = Job(**base)
    store.insert(job)
    store.conn.commit()
    return job


# -- grammar -----------------------------------------------------------------

class TestParse:
    def test_subject_form(self):
        assert marks.parse("applied 362e2ff7") == [marks.Mark("applied", "362e2ff7")]

    def test_short_words_map_to_statuses(self):
        assert marks.parse("later 1a2b3c4d")[0].status == "shortlisted"
        assert marks.parse("skip 1a2b3c4d")[0].status == "not_interested"
        assert marks.parse("not interested 1a2b3c4d")[0].status == "not_interested"
        assert marks.parse("undo 1a2b3c4d")[0].status == "new"

    def test_several_ids_and_several_actions(self):
        found = marks.parse("applied 1a2b3c4d, 5e6f7a8b and skip 9c0d1e2f")
        assert [(m.status, m.id_prefix) for m in found] == [
            ("applied", "1a2b3c4d"), ("applied", "5e6f7a8b"),
            ("not_interested", "9c0d1e2f"),
        ]

    def test_chatter_around_the_mark_is_ignored(self):
        assert marks.parse("applied 362e2ff7 (the arup one, referred by sam)") == [
            marks.Mark("applied", "362e2ff7")
        ]

    def test_an_id_with_no_action_on_its_line_is_nothing(self):
        # The digest's own "id 362e2ff7" lines, quoted back, must be inert.
        assert marks.parse("id 362e2ff7") == []
        assert marks.parse("applied\n362e2ff7") == []

    def test_reading_stops_at_the_quoted_digest(self):
        reply = (
            "applied 1a2b3c4d\n"
            "\n"
            "On Sat, 26 Sep 2026 at 09:00, internship-bot <bot@example.com> wrote:\n"
            "> internship digest — Sat 26 Sep 2026\n"
            "> reply to mark a listing: applied <id> / later <id> / skip <id>\n"
            ">   52.8  WSP — 12 roles, one deadline\n"
            ">          - Mechanical  id 9c0d1e2f\n"
            "> 3 applied · 2 shortlisted\n"
            ">          id 5e6f7a8b\n"
        )
        assert marks.parse(reply) == [marks.Mark("applied", "1a2b3c4d")]

    def test_outlook_style_quote_header_also_stops_it(self):
        reply = "skip 1a2b3c4d\n\nFrom: internship-bot\nSent: Saturday\napplied 9c0d1e2f\n"
        assert marks.parse(reply) == [marks.Mark("not_interested", "1a2b3c4d")]

    def test_the_footer_count_cannot_claim_the_next_rows_id(self):
        # "3 applied" then a row's id on the next line, unquoted (a client
        # that strips quote markers). Action words bind to their own line.
        assert marks.parse("3 applied · 2 shortlisted\n         id 5e6f7a8b\n") == []

    def test_duplicates_collapse(self):
        assert len(marks.parse("applied 1a2b3c4d\napplied 1a2b3c4d")) == 1

    def test_empty(self):
        assert marks.parse("") == []
        assert marks.parse(None) == []


# -- applying ----------------------------------------------------------------

class TestApply:
    def test_writes_status_and_applied_date(self, store):
        job = add(store)
        result = marks.apply(store, marks.parse(f"applied {job.id[:8]}"), when=TODAY)
        assert [a.job.id for a in result.applied] == [job.id]
        got = store.get(job.id)
        assert got.status == "applied"
        assert got.applied_date == TODAY

    def test_later_and_skip(self, store):
        a, b = add(store, title="A"), add(store, title="B")
        marks.apply(store, marks.parse(f"later {a.id[:8]} skip {b.id[:8]}"))
        assert store.get(a.id).status == "shortlisted"
        assert store.get(b.id).status == "not_interested"
        assert store.get(a.id).applied_date is None

    def test_undo_clears_the_date_it_set(self, store):
        job = add(store)
        marks.apply(store, marks.parse(f"applied {job.id[:8]}"), when=TODAY)
        marks.apply(store, marks.parse(f"undo {job.id[:8]}"))
        got = store.get(job.id)
        assert got.status == "new"
        assert got.applied_date is None

    def test_unknown_prefix_is_reported_not_raised(self, store):
        add(store)
        result = marks.apply(store, marks.parse("applied deadbeef"))
        assert result.unknown == ["deadbeef"]
        assert result.applied == []

    def test_ambiguous_prefix_writes_nothing(self, store):
        add(store, id="abcdef0000000000000000000000001")
        add(store, id="abcdef0000000000000000000000002")
        result = marks.apply(store, marks.parse("applied abcdef"))
        assert result.ambiguous == ["abcdef"]
        assert {j.status for j in store.all_jobs()} == {"new"}

    def test_full_id_works_too(self, store):
        job = add(store)
        marks.apply(store, marks.parse(f"skip {job.id}"))
        assert store.get(job.id).status == "not_interested"

    def test_the_pipeline_still_cannot_write_user_columns(self, store):
        # The mark goes through set_user_columns; the allowlist is untouched.
        from src.store import COMPUTED_COLUMNS, USER_COLUMNS
        assert not USER_COLUMNS & set(COMPUTED_COLUMNS)


# -- what the emails carry ---------------------------------------------------

def _digest(jobs, mark_to=BOT, group=False) -> Digest:
    entries = [Entry(list(jobs))] if group else [Entry([j]) for j in jobs]
    section = Section("open", "New and open", "blurb", list(jobs), len(jobs), entries)
    return Digest(sections=[section], subject="s", stats={
        "new": 1, "surfaced": 1, "stored": 1, "applied": 0, "shortlisted": 0,
        "filed_year": 0, "filed_other": 0, "hidden": 0, "with_deadline": 0,
    }, generated=TODAY, since=None, mark_to=mark_to)


class TestLinks:
    def test_mailto_subject_is_the_mark(self):
        job = Job(id="362e2ff7" + "0" * 24, title="Vacation Program", company="Arup")
        link = marks.mailto(BOT, "applied", [job])
        assert link.startswith(f"mailto:{BOT}?subject=applied%20362e2ff7&body=")
        assert "Arup" in link and "Vacation" in link

    def test_a_group_is_one_link_with_every_id(self):
        jobs = [Job(id=f"{i}" * 32, title=f"Role {i}", company="WSP") for i in "ab"]
        link = marks.mailto(BOT, "skip", jobs)
        assert "subject=skip%20aaaaaaaa%20bbbbbbbb" in link
        # And the subject round-trips through the grammar.
        subject = "skip aaaaaaaa bbbbbbbb"
        assert [m.id_prefix for m in marks.parse(subject)] == ["aaaaaaaa", "bbbbbbbb"]

    def test_html_rows_carry_the_four_links(self, store):
        job = add(store)
        html = render_html(_digest([job]))
        for action in ("applied", "later", "notyet", "skip"):
            assert f"subject={action}%20{job.id[:8]}" in html
        assert ">not yet</a>" in html
        assert "Under each listing" in html

    def test_links_are_buttons_with_room_between_them(self, store):
        # Issue #2: 12px text links a dot apart were mis-tapped on a phone.
        job = add(store)
        html = render_html(_digest([job]))
        anchors = re.findall(r'<a href="mailto:[^"]*" style="([^"]*)">([^<]*)</a>', html)
        assert [text for _, text in anchors] == ["applied", "later", "not yet", "skip"]
        for style, _ in anchors:
            assert "display:inline-block" in style and "padding:8px 14px" in style
            assert "margin:0 8px 8px 0" in style      # the gap, and room when they wrap
            assert "white-space:nowrap" in style      # "not yet" never splits

    def test_skip_is_quieter_and_set_apart(self):
        # A wrong skip hides a listing for good, so it is the one to keep a
        # thumb away from.
        job = Job(id="362e2ff7" + "0" * 24, title="Vacation Program", company="Arup")
        skip = marks.button_html(BOT, "skip", [job])
        later = marks.button_html(BOT, "later", [job])
        assert "margin-left" not in later
        # Last, or the `margin:` shorthand before it resets it to 0.
        style = re.search(r'style="([^"]*)"', skip).group(1)
        assert style.endswith("margin-left:20px")
        assert "#0b57d0" in later and "#0b57d0" not in skip

    def test_button_href_is_escaped(self):
        job = Job(id="362e2ff7" + "0" * 24, title='A "quoted" <role>', company="R&D")
        button = marks.button_html(BOT, "applied", [job])
        href = re.search(r'href="([^"]*)"', button).group(1)
        assert "<" not in href and '"' not in href
        assert html.unescape(href) == marks.mailto(BOT, "applied", [job])

    def test_text_rows_carry_the_id_and_the_hint(self, store):
        job = add(store)
        text = render_text(_digest([job]))
        assert f"id {job.id[:8]}" in text
        assert "reply to mark a listing" in text

    def test_no_address_means_no_links_and_no_ids(self, store):
        job = add(store)
        html, text = render_html(_digest([job], mark_to="")), render_text(_digest([job], mark_to=""))
        assert "mailto:" not in html and "Under each listing" not in html
        assert f"id {job.id[:8]}" not in text and "reply to mark" not in text

    def test_group_gets_one_set_of_links_for_all_roles(self, store):
        jobs = [add(store, title=f"Role {i}", closing_date=TODAY) for i in range(3)]
        html = render_html(_digest(jobs, group=True))
        ids = "%20".join(j.id[:8] for j in jobs)
        assert f"subject=applied%20{ids}" in html
        assert "all 3 roles" in html
        text = render_text(_digest(jobs, group=True))
        for j in jobs:
            assert f"id {j.id[:8]}" in text

    def test_the_digest_text_quoted_back_marks_nothing(self, store):
        # The whole point of the id-only text form: the text rendering, quoted
        # under a one-line reply, yields exactly that one mark.
        jobs = [add(store, title=f"Role {i}") for i in range(3)]
        text = render_text(_digest(jobs))
        reply = f"applied {jobs[0].id[:8]}\n\nOn Sat wrote:\n" + "\n".join(
            "> " + line for line in text.splitlines()
        )
        assert marks.parse(reply) == [marks.Mark("applied", jobs[0].id[:8])]

    def test_urgent_alerts_carry_links_too(self, store):
        job = add(store, closing_date=TODAY)
        message = urgent_message(UrgentAlert("Arup", TODAY, [job]), TODAY, mark_to=BOT)
        assert f"subject=applied%20{job.id[:8]}" in message.html
        assert f"id {job.id[:8]}" in message.text
        many = urgent_message(UrgentAlert("Arup", TODAY, [job, add(store, closing_date=TODAY)]),
                              TODAY, mark_to=BOT)
        assert "all 2 roles" in many.html


# -- reading them back -------------------------------------------------------

def _mail(sender: str, subject: str, body: str = "", uid: int = 1) -> bytes:
    return (
        f"From: {sender}\r\nTo: {BOT}\r\nSubject: {subject}\r\n"
        f"Date: Tue, 22 Sep 2026 18:30:00 +1000\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n\r\n{body}"
    ).encode()


class FakeIMAP:
    """Same shape as tests/test_gmail_fetch.py's, plus a FROM filter."""

    def __init__(self, messages: dict[int, bytes], uidvalidity=7):
        self.messages = messages
        self.uidvalidity = uidvalidity
        self.commands: list[tuple] = []
        self.selected: list[tuple] = []
        self.logged_out = False

    def select(self, folder, readonly=False):
        self.selected.append((folder, readonly))
        return "OK", [b"1"]

    def status(self, folder, what):
        return "OK", [f'"{folder}" (UIDVALIDITY {self.uidvalidity})'.encode()]

    def uid(self, command, *args):
        self.commands.append((command,) + args)
        if command == "SEARCH":
            criteria = [str(a) for a in args if a is not None]
            low = 0
            if criteria[0].startswith("UID "):
                low = int(criteria[0].split()[1].split(":")[0])
            sender = criteria[criteria.index("FROM") + 1].strip('"') if "FROM" in criteria else None
            found = [
                u for u, raw in sorted(self.messages.items())
                if u >= low and (sender is None or f"From: {sender}".encode() in raw)
            ] or [max(self.messages)]
            return "OK", [" ".join(str(u) for u in found).encode()]
        if command == "FETCH":
            raw = self.messages.get(int(args[0]))
            if raw is None:
                return "NO", []
            return "OK", [(b"1 (UID x BODY[] {n}", raw), b")"]
        raise AssertionError(command)

    def logout(self):
        self.logged_out = True
        return "BYE", []


@pytest.fixture
def config():
    return Config({"gmail": {"lookback_days": 14, "max_messages_per_label": 200},
                   "marks": {"folder": "INBOX", "senders": [ME]}})


@pytest.fixture
def marks_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(marks_ingest, "MARKS_DIR", tmp_path / "marks")
    return tmp_path / "marks"


class TestFetch:
    def test_applies_a_mark_sent_from_the_link(self, store, config, marks_dir):
        job = add(store)
        conn = FakeIMAP({4: _mail(ME, f"applied {job.id[:8]}", "Arup — Engineering Intern")})
        stats = marks_ingest.fetch(config, store, connection=conn, today=TODAY)
        assert stats.messages_seen == 1 and len(stats.applied) == 1
        got = store.get(job.id)
        assert got.status == "applied"
        assert got.applied_date == date(2026, 9, 22)        # sent, not ingested

    def test_read_only_and_searched_by_sender(self, store, config, marks_dir):
        add(store)
        conn = FakeIMAP({1: _mail(ME, "hello")})
        marks_ingest.fetch(config, store, connection=conn, today=TODAY)
        assert conn.selected == [('"INBOX"', True)]
        search = [c for c in conn.commands if c[0] == "SEARCH"][0]
        assert "FROM" in search and f'"{ME}"' in search
        fetch = [c for c in conn.commands if c[0] == "FETCH"][0]
        assert "BODY.PEEK[]" in fetch[-1]
        assert not any(c[0] in ("STORE", "COPY", "EXPUNGE") for c in conn.commands)

    def test_a_stranger_cannot_mark(self, store, config, marks_dir):
        job = add(store)
        # The fake honours FROM, as Gmail does. The next test checks the
        # in-code gate on its own.
        conn = FakeIMAP({1: _mail("someone@else.com", f"applied {job.id[:8]}")})
        stats = marks_ingest.fetch(
            Config({"gmail": {}, "marks": {"senders": [ME]}}), store,
            connection=conn, today=TODAY,
        )
        assert store.get(job.id).status == "new"
        assert stats.applied == []

    def test_in_code_gate_holds_when_the_search_is_loose(self, store, config, marks_dir):
        job = add(store)
        raw = _mail("someone@else.com", f"applied {job.id[:8]}")
        stats = marks_ingest.MarkStats()
        marks_ingest._handle(raw, store, frozenset({ME}), TODAY, stats)
        assert stats.rejected_senders == 1
        assert store.get(job.id).status == "new"

    def test_reply_body_works_and_quote_is_ignored(self, store, config, marks_dir):
        a, b = add(store, title="A"), add(store, title="B")
        body = (f"later {a.id[:8]}\n\nOn Sat wrote:\n> applied {b.id[:8]}\n")
        conn = FakeIMAP({1: _mail(ME, "Re: [internships] 3 new", body)})
        marks_ingest.fetch(config, store, connection=conn, today=TODAY)
        assert store.get(a.id).status == "shortlisted"
        assert store.get(b.id).status == "new"

    def test_watermark_moves_and_a_rerun_refetches_nothing(self, store, config, marks_dir):
        job = add(store)
        conn = FakeIMAP({3: _mail(ME, f"skip {job.id[:8]}")})
        marks_ingest.fetch(config, store, connection=conn, today=TODAY)
        assert store.get_mail_state(marks_ingest.SOURCE)["last_uid"] == 3
        again = FakeIMAP({3: _mail(ME, f"skip {job.id[:8]}")})
        stats = marks_ingest.fetch(config, store, connection=again, today=TODAY)
        assert stats.messages_seen == 0            # the `*` trap is filtered

    def test_cached_before_parsing_and_replayable(self, store, config, marks_dir):
        job = add(store)
        conn = FakeIMAP({2: _mail(ME, f"applied {job.id[:8]}")})
        marks_ingest.fetch(config, store, connection=conn, today=TODAY)
        cached = list(marks_dir.rglob("*.eml"))
        assert len(cached) == 1
        store.set_user_columns(job.id, status="new", applied_date="")
        store.conn.commit()
        stats = marks_ingest.fetch(config, store, replay=True, today=TODAY)
        assert stats.replayed and store.get(job.id).status == "applied"

    def test_replay_with_no_cache_is_quiet(self, store, config, marks_dir):
        stats = marks_ingest.fetch(config, store, replay=True, today=TODAY)
        assert stats.error == "" and stats.messages_seen == 0

    def test_no_sender_configured_and_no_digest_address_is_an_error(self, store, marks_dir):
        stats = marks_ingest.fetch(Config({"marks": {}}), store, connection=FakeIMAP({}))
        assert "sender" in stats.error

    def test_disabled(self, store, marks_dir):
        conn = FakeIMAP({1: _mail(ME, "applied 1a2b3c4d")})
        stats = marks_ingest.fetch(Config({"marks": {"enabled": False, "senders": [ME]}}),
                                   store, connection=conn)
        assert stats.messages_seen == 0 and conn.commands == []


# -- surviving the sheet -----------------------------------------------------

class FakeWorksheet:
    def __init__(self, grid=None):
        self.grid = [list(r) for r in (grid or [])]

    def get_all_values(self):
        return [list(r) for r in self.grid]

    def batch_update(self, updates, value_input_option=None):
        for update in updates:
            n = int("".join(c for c in update["range"].split(":")[0] if c.isdigit()))
            while len(self.grid) < n:
                self.grid.append([""] * len(HEADERS))
            self.grid[n - 1] = [str(v) for v in update["values"][0]]

    def append_rows(self, rows, value_input_option=None):
        self.grid.extend([str(v) for v in row] for row in rows)

    def update(self, values, range_name=None, value_input_option=None):
        if not self.grid:
            self.grid.append([])
        self.grid[0] = [str(v) for v in values[0]]

    def freeze(self, rows=0):
        pass


def _cell(sheet, job_id, header):
    row = next(r for r in sheet.grid[1:] if r[0] == job_id)
    return row[HEADERS.index(header)]


class TestSheetDoesNotRevertAMark:
    def test_later_then_applied_survives_the_sync(self, store):
        job = add(store)
        sheet = FakeWorksheet()
        SheetSync(sheet, store).sync()                       # row appended, status new

        marks.apply(store, marks.parse(f"later {job.id[:8]}"))
        SheetSync(sheet, store).sync()
        assert _cell(sheet, job.id, "status") == "shortlisted"

        # The sheet now SAYS shortlisted. Before the mirror, this echo won.
        marks.apply(store, marks.parse(f"applied {job.id[:8]}"), when=TODAY)
        stats = SheetSync(sheet, store).sync()
        assert stats.pulled == 0
        assert store.get(job.id).status == "applied"
        assert _cell(sheet, job.id, "status") == "applied"
        assert _cell(sheet, job.id, "applied_date") == TODAY.isoformat()

    def test_a_real_sheet_edit_still_wins(self, store):
        job = add(store)
        sheet = FakeWorksheet()
        SheetSync(sheet, store).sync()
        marks.apply(store, marks.parse(f"later {job.id[:8]}"))
        SheetSync(sheet, store).sync()
        # I type over it on the phone.
        row = next(r for r in sheet.grid[1:] if r[0] == job.id)
        row[HEADERS.index("status")] = "rejected"
        row[HEADERS.index("notes")] = "no reply"
        stats = SheetSync(sheet, store).sync()
        assert stats.pulled == 1
        assert store.get(job.id).status == "rejected"
        assert store.get(job.id).notes == "no reply"

    def test_undo_by_email_clears_the_sheet_cells_too(self, store):
        job = add(store)
        sheet = FakeWorksheet()
        SheetSync(sheet, store).sync()
        marks.apply(store, marks.parse(f"applied {job.id[:8]}"), when=TODAY)
        SheetSync(sheet, store).sync()
        marks.apply(store, marks.parse(f"undo {job.id[:8]}"))
        SheetSync(sheet, store).sync()
        assert store.get(job.id).status == "new"
        assert _cell(sheet, job.id, "status") == "new"
        assert _cell(sheet, job.id, "applied_date") == ""

    def test_rows_the_push_never_recorded_behave_as_before(self, store):
        # A sheet that predates the mirror table: its cells are still mine.
        job = add(store)
        grid = [list(HEADERS), [str(v) for v in job_row(job)]]
        grid[1][HEADERS.index("status")] = "applied"
        sheet = FakeWorksheet(grid)
        SheetSync(sheet, store).sync()
        assert store.get(job.id).status == "applied"
