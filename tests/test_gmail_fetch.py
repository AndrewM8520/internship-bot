"""IMAP ingest. The read-only guarantees are the point of this file.

A bug here is not recoverable: it marks a hundred alerts as read, or worse,
and destroys the fixture archive the parsers depend on.
"""

from datetime import date

import pytest

from src.config import Config
from src.ingest import gmail
from src.models import Job
from src.store import Store


def _message(subject: str = "New jobs for you") -> bytes:
    return (
        f"From: alerts@gradconnection.com\r\n"
        f"To: alerts@example.com\r\n"
        f"Subject: {subject}\r\n"
        f"Date: Wed, 12 Aug 2026 06:00:00 +1000\r\n"
        f"Content-Type: text/html; charset=utf-8\r\n"
        f"\r\n"
        f"<html><body><a href='https://au.gradconnection.com/employers/arup/"
        f"jobs/arup-vacation-2027/'>Engineering Vacation Program</a></body></html>"
    ).encode()


class FakeIMAP:
    """Records every command so the tests can assert on what was NOT sent."""

    def __init__(self, uids=(1, 2, 3), uidvalidity=99, messages=None):
        self.uids = list(uids)
        self.uidvalidity = uidvalidity
        self.messages = messages or {u: _message(f"alert {u}") for u in uids}
        self.commands: list[tuple] = []
        self.selected: list[tuple[str, bool]] = []
        self.logged_out = False

    def select(self, folder, readonly=False):
        self.selected.append((folder, readonly))
        self.commands.append(("SELECT", folder, readonly))
        return "OK", [b"3"]

    def status(self, folder, what):
        self.commands.append(("STATUS", folder, what))
        return "OK", [f'"{folder}" (UIDVALIDITY {self.uidvalidity})'.encode()]

    def uid(self, command, *args):
        self.commands.append(("UID", command) + args)
        if command == "SEARCH":
            criteria = " ".join(str(a) for a in args if a is not None)
            if criteria.startswith("UID "):
                low = int(criteria.split()[1].split(":")[0])
                # The real server returns the highest UID even when the range
                # is empty. Reproduce that trap faithfully.
                found = [u for u in self.uids if u >= low] or self.uids[-1:]
                return "OK", [" ".join(str(u) for u in found).encode()]
            return "OK", [" ".join(str(u) for u in self.uids).encode()]
        if command == "FETCH":
            requested = int(args[0])
            raw = self.messages.get(requested)
            if raw is None:
                return "NO", []
            return "OK", [(f"1 (UID {requested} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        raise AssertionError(f"unexpected UID command: {command}")

    def logout(self):
        self.logged_out = True
        return "BYE", []


@pytest.fixture
def config():
    return Config({
        "gmail": {
            "host": "imap.gmail.com",
            "lookback_days": 14,
            "max_messages_per_label": 200,
            "labels": [{"folder": "src/gradconnection", "source": "gradconnection"}],
        }
    })


@pytest.fixture
def fake_parse(monkeypatch):
    """One listing per message, without depending on a real parser."""
    calls = []

    def parse(source, msg, today):
        calls.append((source, msg.get("Subject")))
        return [Job(title="Engineering Vacation Program", company="Arup",
                    source=source, all_sources=source,
                    source_ids=f"{source}:{msg.get('Subject')}")]

    monkeypatch.setattr(gmail, "parse_message", parse)
    monkeypatch.setattr(gmail, "known_sources", lambda: frozenset({"gradconnection"}))
    return calls


@pytest.fixture
def mail_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(gmail, "MAIL_DIR", tmp_path / "mail")
    return tmp_path / "mail"


class TestReadOnly:
    def test_select_is_always_readonly(self, config, fake_parse, mail_dir):
        conn = FakeIMAP()
        gmail.fetch(config, None, connection=conn)
        assert conn.selected, "the folder was never selected"
        assert all(readonly for _, readonly in conn.selected), \
            "SELECT must be issued with readonly=True (EXAMINE)"

    def test_fetch_uses_peek_so_seen_is_never_set(self, config, fake_parse, mail_dir):
        conn = FakeIMAP()
        gmail.fetch(config, None, connection=conn)
        fetches = [c for c in conn.commands if c[:2] == ("UID", "FETCH")]
        assert fetches
        for command in fetches:
            assert "BODY.PEEK[]" in command[-1]
            assert "BODY[]" not in command[-1].replace("BODY.PEEK[]", "")

    def test_no_mutating_command_is_ever_issued(self, config, fake_parse, mail_dir):
        conn = FakeIMAP()
        gmail.fetch(config, None, connection=conn)
        issued = {c[1] if c[0] == "UID" else c[0] for c in conn.commands}
        assert not issued & {"STORE", "EXPUNGE", "COPY", "DELETE", "MOVE", "APPEND"}

    def test_source_module_contains_no_mutating_verbs(self):
        """Belt and braces: grep the module itself."""
        from pathlib import Path
        source = Path(gmail.__file__).read_text()
        code = "\n".join(
            line for line in source.splitlines()
            if not line.strip().startswith(("#", "*", '"""'))
        )
        for verb in ('"STORE"', '"EXPUNGE"', '"COPY"', '"DELETE"'):
            assert verb not in code


class TestCaching:
    def test_raw_message_is_cached_before_parsing(self, config, mail_dir, monkeypatch):
        """A parser bug must never cost the message."""
        seen_on_disk = []

        def exploding_parse(source, msg, today):
            run = gmail.newest_cached_run()
            files = sorted((mail_dir / run).rglob("*.eml")) if run else []
            seen_on_disk.append(len(files))
            raise ValueError("parser bug")

        monkeypatch.setattr(gmail, "parse_message", exploding_parse)
        monkeypatch.setattr(gmail, "known_sources", lambda: frozenset({"gradconnection"}))

        jobs, stats = gmail.fetch(config, None, connection=FakeIMAP(uids=(1,)))

        assert seen_on_disk == [1], "the .eml must exist before the parser runs"
        assert jobs == []
        source = stats.per_source["gradconnection"]
        assert source.parser_errors == 1
        assert source.empty_messages == 1, "parser rot is watched in the empty column"
        assert "parser bug" in source.error

    def test_replay_reparses_cached_mail_with_no_connection(
        self, config, fake_parse, mail_dir
    ):
        gmail.fetch(config, None, connection=FakeIMAP(uids=(1, 2, 3)))

        jobs, stats = gmail.fetch(config, None, replay=True)
        assert stats.replayed is True
        assert len(jobs) == 3
        assert stats.per_source["gradconnection"].messages_seen == 3

    def test_replay_with_no_cache_reports_rather_than_crashing(self, config, mail_dir):
        jobs, stats = gmail.fetch(config, None, replay=True)
        assert jobs == []
        assert any("no cached runs" in e for e in stats.errors)


def fetch_and_commit(config, store, conn):
    """What run_ingest.py does: fetch, store the listings, THEN the watermark.

    The order is the fix for the watermark advancing past mail that was never
    persisted, so the tests go through it rather than around it.
    """
    jobs, stats = gmail.fetch(config, store, connection=conn)
    gmail.commit_state(store, stats, date.today())
    return jobs, stats


class TestWatermarkFollowsTheData:
    """The watermark is earned by a fetch and committed by the caller, once
    the listings are in SQLite. Committed at fetch time, any exception in
    between -- a parser on a changed template, most realistically -- lost the
    listings while the watermark claimed they had been handled, and IMAP
    never offered those messages again."""

    def test_fetch_alone_does_not_move_the_watermark(
        self, config, fake_parse, mail_dir, tmp_path
    ):
        store = Store(tmp_path / "t.db")
        jobs, stats = gmail.fetch(config, store, connection=FakeIMAP(uids=(1, 2, 3)))
        assert len(jobs) == 3
        assert store.get_mail_state("src/gradconnection") is None
        assert [(p.folder, p.last_uid) for p in stats.pending_state] == \
            [("src/gradconnection", 3)]
        store.close()

    def test_a_crash_before_the_commit_leaves_the_mail_refetchable(
        self, config, fake_parse, mail_dir, tmp_path
    ):
        store = Store(tmp_path / "t.db")
        gmail.fetch(config, store, connection=FakeIMAP(uids=(1, 2, 3)))
        # …run dies here: nothing committed, so the next run re-reads.
        jobs, _ = fetch_and_commit(config, store, FakeIMAP(uids=(1, 2, 3)))
        assert len(jobs) == 3
        assert store.get_mail_state("src/gradconnection")["last_uid"] == 3
        store.close()

    def test_committing_twice_is_idempotent(
        self, config, fake_parse, mail_dir, tmp_path
    ):
        store = Store(tmp_path / "t.db")
        _jobs, stats = gmail.fetch(config, store, connection=FakeIMAP(uids=(1, 2)))
        assert gmail.commit_state(store, stats, date.today()) == 1
        gmail.commit_state(store, stats, date.today())
        assert store.get_mail_state("src/gradconnection")["last_uid"] == 2
        store.close()

    def test_a_storeless_run_commits_nothing_and_does_not_raise(
        self, config, fake_parse, mail_dir
    ):
        _jobs, stats = gmail.fetch(config, None, connection=FakeIMAP(uids=(1, 2)))
        assert gmail.commit_state(None, stats, date.today()) == 0

    def test_a_uid_the_server_would_not_hand_over_holds_the_watermark_back(
        self, config, fake_parse, mail_dir, tmp_path
    ):
        """A transient FETCH failure used to be skipped while the UIDs after it
        advanced the watermark past it, so that message was never offered
        again. Stopping at the gap costs a re-fetch of the ones after it, and
        dedupe collapses those."""
        store = Store(tmp_path / "t.db")
        partial = FakeIMAP(uids=(1, 2, 3),
                           messages={1: _message("alert 1"), 3: _message("alert 3")})
        jobs, stats = fetch_and_commit(config, store, partial)

        assert len(jobs) == 2, "the messages that did arrive are still parsed"
        assert stats.per_source["gradconnection"].fetch_failures == 1
        assert store.get_mail_state("src/gradconnection")["last_uid"] == 1

        # Next run: 2 and 3 are both offered again.
        again = FakeIMAP(uids=(1, 2, 3))
        jobs2, _ = fetch_and_commit(config, store, again)
        assert len(jobs2) == 2
        assert store.get_mail_state("src/gradconnection")["last_uid"] == 3
        store.close()


class TestWatermark:
    def test_watermark_advances_and_skips_already_seen_mail(
        self, config, fake_parse, mail_dir, tmp_path
    ):
        store = Store(tmp_path / "t.db")
        conn = FakeIMAP(uids=(1, 2, 3), uidvalidity=99)
        jobs, _ = fetch_and_commit(config, store, conn)
        assert len(jobs) == 3
        assert store.get_mail_state("src/gradconnection") == {
            "uidvalidity": 99, "last_uid": 3, "last_run": date.today().isoformat(),
        }

        # Second run, nothing new. The server still returns UID 3 for "4:*".
        conn2 = FakeIMAP(uids=(1, 2, 3), uidvalidity=99)
        jobs2, _ = fetch_and_commit(config, store, conn2)
        assert jobs2 == [], "already-seen mail must not be re-parsed"
        store.close()

    def test_new_mail_after_the_watermark_is_picked_up(
        self, config, fake_parse, mail_dir, tmp_path
    ):
        store = Store(tmp_path / "t.db")
        fetch_and_commit(config, store, FakeIMAP(uids=(1, 2), uidvalidity=99))

        conn = FakeIMAP(uids=(1, 2, 3, 4), uidvalidity=99)
        jobs, _ = fetch_and_commit(config, store, conn)
        assert len(jobs) == 2
        assert store.get_mail_state("src/gradconnection")["last_uid"] == 4
        store.close()

    def test_uidvalidity_change_discards_the_watermark(
        self, config, fake_parse, mail_dir, tmp_path
    ):
        """After a renumber the stored UID points at a different message.
        Trusting it would silently skip real mail."""
        store = Store(tmp_path / "t.db")
        fetch_and_commit(config, store, FakeIMAP(uids=(1, 2, 3), uidvalidity=99))

        conn = FakeIMAP(uids=(1, 2, 3), uidvalidity=100)
        jobs, stats = fetch_and_commit(config, store, conn)

        assert len(jobs) == 3, "the whole window must be re-read after a renumber"
        assert "UIDVALIDITY" in stats.per_source["gradconnection"].error
        assert store.get_mail_state("src/gradconnection")["uidvalidity"] == 100
        store.close()

    def test_first_run_uses_the_date_window(self, config, fake_parse, mail_dir):
        conn = FakeIMAP()
        gmail.fetch(config, None, connection=conn)
        searches = [c for c in conn.commands if c[:2] == ("UID", "SEARCH")]
        assert any("SINCE" in str(c) for c in searches)


class TestLabelSelection:
    def test_labels_without_a_registered_parser_are_not_fetched(self, mail_dir):
        """Downloading mail nothing can read spends the user's fixture budget
        and fills the report with phantom '0 listings' rows."""
        config = Config({"gmail": {"labels": [
            {"folder": "src/gradconnection", "source": "gradconnection"},
            {"folder": "src/linkedin", "source": "linkedin"},
        ]}})
        assert [e["source"] for e in gmail.configured_labels(config)] == \
            [s for s in ("gradconnection", "linkedin") if s in gmail.known_sources()]

    def test_sources_filter_narrows_further(self, config, mail_dir):
        assert gmail.configured_labels(config, {"prosple"}) == []

    def test_a_broken_folder_does_not_cost_the_others(self, fake_parse, mail_dir):
        config = Config({"gmail": {"labels": [
            {"folder": "src/missing", "source": "gradconnection"},
        ]}})

        class Unselectable(FakeIMAP):
            def select(self, folder, readonly=False):
                self.selected.append((folder, readonly))
                return "NO", [b"nonexistent"]

        jobs, stats = gmail.fetch(config, None, connection=Unselectable())
        assert jobs == []
        assert "cannot select" in stats.per_source["gradconnection"].error


class TestStats:
    def test_messages_that_parse_to_nothing_are_counted(
        self, config, mail_dir, monkeypatch
    ):
        """The parser-rot early warning: a template change shows up as
        messages arriving and no listings coming out."""
        monkeypatch.setattr(gmail, "parse_message", lambda *a: [])
        monkeypatch.setattr(gmail, "known_sources", lambda: frozenset({"gradconnection"}))

        _, stats = gmail.fetch(config, None, connection=FakeIMAP(uids=(1, 2)))
        assert stats.messages_seen == 2
        assert stats.listings == 0
        assert stats.empty_messages == 2


class TestLocalDates:
    """first_seen must be the LOCAL date.

    Sydney is UTC+10, so between midnight and 10am local the UTC date is
    still yesterday -- and the ingest timer fires at 07:30, inside that
    window. Meanwhile run_digest.py writes its `since` watermark from
    date.today(), local. Mixing the two dates listings a day early and makes
    them look older than they are to the digest's "new since" comparison.
    """

    def test_parsers_are_handed_the_local_date(self, config, mail_dir, monkeypatch):
        """`today` is what every parser stamps first_seen and last_seen with."""
        seen = []
        monkeypatch.setattr(gmail, "parse_message",
                            lambda source, msg, today: seen.append(today) or [])
        monkeypatch.setattr(gmail, "known_sources",
                            lambda: frozenset({"gradconnection"}))

        gmail.fetch(config, None, connection=FakeIMAP(uids=(1,)))
        assert seen == [date.today()]

    def test_the_watermark_uses_the_local_date(self, config, fake_parse,
                                               mail_dir, tmp_path):
        store = Store(tmp_path / "t.db")
        fetch_and_commit(config, store, FakeIMAP(uids=(1, 2)))
        state = store.get_mail_state("src/gradconnection")
        assert state["last_run"] == date.today().isoformat()
        store.close()


class TestDroppedConnection:
    """2026-09-30 on the NAS: Gmail dropped the socket on the first label
    ("socket error: EOF occurred in violation of protocol"), every later
    label reused the dead connection, and the whole source was reported down.
    """

    @pytest.fixture
    def two_labels(self, monkeypatch, fake_parse):
        monkeypatch.setattr(gmail, "known_sources",
                            lambda: frozenset({"gradconnection", "prosple"}))
        return Config({"gmail": {"labels": [
            {"folder": "src/gradconnection", "source": "gradconnection"},
            {"folder": "src/prosple", "source": "prosple"},
        ]}})

    class Dropped(FakeIMAP):
        """Aborts on the first UID command, and is dead after that."""

        def uid(self, command, *args):
            raise gmail.imaplib.IMAP4.abort(
                "socket error: EOF occurred in violation of protocol")

    def test_a_dropped_connection_is_replaced_and_the_folder_retried(
        self, two_labels, mail_dir
    ):
        dead, fresh = self.Dropped(), FakeIMAP(uids=(1, 2))
        jobs, stats = gmail.fetch(two_labels, None, connection=dead,
                                  connect=lambda: fresh)
        assert stats.errors == []
        assert len(jobs) == 4                     # 2 per label, both labels
        assert stats.per_source["gradconnection"].messages_seen == 2
        assert stats.per_source["prosple"].messages_seen == 2
        assert dead.logged_out and fresh.logged_out

    def test_reconnecting_once_per_drop_not_forever(self, two_labels, mail_dir):
        made = []

        def connect():
            made.append(self.Dropped())
            return made[-1]

        jobs, stats = gmail.fetch(two_labels, None, connection=self.Dropped(),
                                  connect=connect)
        assert jobs == []
        assert len(stats.errors) == 2             # each label reported, once
        assert len(made) == 2                     # one retry per label

    def test_a_failed_reconnect_costs_only_that_label(self, two_labels, mail_dir):
        attempts = iter([OSError("network unreachable"), FakeIMAP(uids=(1,))])

        def connect():
            got = next(attempts)
            if isinstance(got, Exception):
                raise got
            return got

        jobs, stats = gmail.fetch(two_labels, None, connection=self.Dropped(),
                                  connect=connect)
        assert stats.per_source["gradconnection"].error == "network unreachable"
        assert stats.per_source["prosple"].error == ""
        assert len(jobs) == 1

    def test_a_refused_command_is_not_retried(self, config, fake_parse, mail_dir):
        class Refuses(FakeIMAP):
            def uid(self, command, *args):
                raise gmail.imaplib.IMAP4.error("BAD command")

        def connect():
            raise AssertionError("a refused command must not reconnect")

        _, stats = gmail.fetch(config, None, connection=Refuses(), connect=connect)
        assert "BAD command" in stats.per_source["gradconnection"].error
