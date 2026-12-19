"""Per-source health, reported in the digest because nothing else is read.

Every partial failure in the ingest is caught so one broken source cannot cost
the others -- and then exits 0 into a journal nobody opens.
"""

from datetime import date, datetime, timedelta

import pytest

from src import health
from src.config import Config
from src.digest import build, render_html, render_text
from src.health import SourceRun
from src.store import Store

TODAY = date(2026, 9, 19)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "health.db")
    yield s
    s.close()


@pytest.fixture
def config():
    return Config({"digest": {"stale_after_days": 5},
                   "watchlist_check": {"zero_streak_warn": 3, "error_streak_warn": 3}})


def run(store, source, days_ago, *, ok=True, **kw):
    when = datetime.combine(TODAY - timedelta(days=days_ago), datetime.min.time())
    store.record_source_run(when.replace(hour=7, minute=30), SourceRun(source, ok, **kw))


def test_a_dead_mailbox_is_not_masked_by_a_working_adzuna(store, config):
    """The old check took max(last_seen) over every listing. Adzuna is four
    rows in five, so while it worked nothing else could be seen to fail."""
    for d in (5, 3, 1):
        run(store, "adzuna", d, listings=400)
        run(store, "seek", d, ok=False, error="IMAP connect/login failed: AUTHENTICATIONFAILED")
    run(store, "seek", 9, listings=12, messages=2)

    report = health.report(store, config, today=TODAY)
    assert len(report.alarms) == 1
    assert report.alarms[0].startswith("seek: the last 3 fetch(es) failed")
    assert "AUTHENTICATIONFAILED" in report.alarms[0]
    assert (report.sources_ok, report.sources_seen) == (1, 2)


def test_one_bad_run_is_weather_not_an_outage(store, config):
    run(store, "seek", 3, listings=5, messages=1)
    run(store, "seek", 1, ok=False, error="timed out")
    assert health.report(store, config, today=TODAY).alarms == []


def test_a_parser_that_finds_nothing_in_real_mail_is_reported(store, config):
    """Parser rot does not raise. The alerts arrive, and parse to zero jobs."""
    run(store, "linkedin", 4, messages=3, listings=0, empty=3)
    run(store, "linkedin", 2, messages=4, listings=0, empty=4)
    report = health.report(store, config, today=TODAY, since=TODAY - timedelta(days=7))
    assert "linkedin: 7 alert email(s)" in report.alarms[0]
    assert "parsed to 0 listings" in report.alarms[0]


def test_a_quiet_mailbox_is_not_a_broken_one(store, config):
    run(store, "indeed", 4, messages=0, listings=0)
    run(store, "indeed", 2, messages=0, listings=0)
    assert health.report(store, config, today=TODAY).alarms == []


def test_some_empty_messages_are_normal(store, config):
    """LinkedIn sends marketing under the alert label; 2 of 7 parse to
    nothing every run. Only ALL of them failing is the signal."""
    run(store, "linkedin", 2, messages=7, listings=36, empty=2)
    assert health.report(store, config, today=TODAY).alarms == []


def test_an_employer_that_answers_and_lists_nothing_gets_a_note(store, config):
    """ABB and Thales: HTTP 200, no errors, no listings, for five weeks."""
    for d in (5, 3, 1):
        run(store, "watchlist:thales", d, listings=0)
        run(store, "watchlist:smec", d, listings=12)
    report = health.report(store, config, today=TODAY)
    assert report.alarms == []                  # a note, not a fright
    assert len(report.notes) == 1
    assert report.notes[0].startswith("thales: answered but listed nothing for 3 runs")
    assert report.sources_seen == 0             # employers are not top-level sources


def test_a_listing_resets_the_zero_streak(store, config):
    run(store, "watchlist:abb", 5, listings=0)
    run(store, "watchlist:abb", 3, listings=2)
    run(store, "watchlist:abb", 1, listings=0)
    assert health.report(store, config, today=TODAY).notes == []


def test_no_recorded_runs_says_nothing(store, config):
    report = health.report(store, config, today=TODAY)
    assert (report.alarms, report.notes, report.healthy_line) == ([], [], "")


class _Adzuna:
    def __init__(self, errors=(), replayed=False):
        self.errors, self.replayed = list(errors), replayed


def test_a_replay_records_nothing():
    runs = health.runs_from_stats(fetch_stats=_Adzuna(replayed=True), adzuna_listings=400)
    assert runs == []


def test_adzuna_errors_with_results_are_not_a_failure():
    """A 429 on page 14 after 300 results is a partial run, not an outage."""
    ok = health.runs_from_stats(fetch_stats=_Adzuna(["429"]), adzuna_listings=300)
    down = health.runs_from_stats(fetch_stats=_Adzuna(["401 Unauthorized"]), adzuna_listings=0)
    assert ok[0].ok is True
    assert down[0].ok is False
    assert health.is_critical(down) == ["adzuna: 401 Unauthorized"]


def test_a_failed_login_marks_every_mail_source_down():
    class Mail:
        per_source, replayed = {}, False
        errors = ["IMAP connect/login failed: bad password"]

    runs = health.runs_from_stats(mail_stats=Mail(), mail_sources=["seek", "prosple"])
    assert [(r.source, r.ok) for r in runs] == [("seek", False), ("prosple", False)]
    assert len(health.is_critical(runs)) == 2


def test_one_employer_being_down_is_not_critical():
    runs = [SourceRun("watchlist", True, listings=20),
            SourceRun("watchlist:boeing", False, error="HTTP 503")]
    assert health.is_critical(runs) == []


class TestInTheDigest:
    def test_an_alarm_comes_first_and_makes_an_empty_digest_send(self, store, config):
        for d in (3, 1):
            run(store, "prosple", d, ok=False, error="login failed")
        digest = build(store, config, today=TODAY, since=None)
        assert not digest.is_empty
        text = render_text(digest)
        assert text.index("A SOURCE IS DOWN") < text.index("new ·")
        assert "prosple: the last 2 fetch(es) failed" in text
        assert "A source is down" in render_html(digest)

    def test_a_healthy_week_is_one_quiet_line(self, store, config):
        run(store, "adzuna", 1, listings=400)
        run(store, "seek", 1, listings=10, messages=2)
        digest = build(store, config, today=TODAY, since=None)
        assert digest.is_empty
        assert "sources: all 2 sources fetched without error" in render_text(digest)
        assert "SOURCE IS DOWN" not in render_text(digest)


class TestSilentMailbox:
    """A mail source that stops receiving mail fails nothing and parses
    nothing. GradConnection went quiet on 9 Nov 2026 and every run reported
    it healthy until its shutdown notice tripped the rot alarm instead."""

    @pytest.fixture
    def config(self):
        return Config({
            "digest": {"stale_after_days": 5, "mail_silent_after_days": 21},
            "gmail": {"labels": [{"folder": "src/seek", "source": "seek"},
                                 {"folder": "src/prosple", "source": "prosple"}]},
        })

    def test_three_weeks_without_mail_is_a_note(self, store, config):
        run(store, "seek", 30, messages=3, listings=20)
        for d in (20, 10, 1):
            run(store, "seek", d, messages=0, listings=0)
        report = health.report(store, config, today=TODAY)
        assert report.alarms == []
        (note,) = report.notes
        assert note.startswith("seek: no alert email since 20 Aug")

    def test_recent_mail_says_nothing(self, store, config):
        run(store, "seek", 30, messages=0)
        run(store, "seek", 6, messages=2, listings=9)
        run(store, "seek", 1, messages=0)
        assert health.report(store, config, today=TODAY).notes == []

    def test_a_short_history_is_not_called_silent(self, store, config):
        run(store, "prosple", 4, messages=0)
        run(store, "prosple", 1, messages=0)
        assert health.report(store, config, today=TODAY).notes == []

    def test_a_retired_label_is_not_reported_at_all(self, store, config):
        """GradConnection's shutdown notice parsed to nothing, which reads as
        parser rot. With its label gone it is retired, not broken."""
        run(store, "gradconnection", 3, messages=1, listings=0, empty=1)
        run(store, "seek", 1, messages=2, listings=10)
        report = health.report(store, config, today=TODAY)
        assert report.alarms == [] and report.notes == []
        assert report.sources_seen == 1

    def test_zero_switches_it_off(self, store, config):
        config = Config({**config._data, "digest": {"mail_silent_after_days": 0}})
        run(store, "seek", 60, messages=3, listings=20)
        run(store, "seek", 1, messages=0)
        assert health.report(store, config, today=TODAY).notes == []


def test_ingest_dates_are_the_distinct_days_with_a_live_fetch(store):
    """What dedupe measures a listing's silence against."""
    run(store, "seek", 3, messages=1)
    run(store, "adzuna", 3, listings=10)
    run(store, "seek", 1, messages=0)
    assert store.ingest_dates() == [TODAY - timedelta(days=3), TODAY - timedelta(days=1)]
