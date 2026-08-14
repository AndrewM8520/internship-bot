"""The OnFailure notifier.

Nothing here sends: the Mailer is replaced, exactly as everywhere else in this
suite. A notifier is the one script where an accidental live send is most
likely, because it is invoked from a context that is already broken.
"""

from __future__ import annotations

import subprocess

import pytest

from tools import report_failure


class FakeMailer:
    def __init__(self, config):
        self.sent = []
        FakeMailer.last = self

    def send(self, message):
        self.sent.append(message)


@pytest.fixture
def mailer(monkeypatch):
    monkeypatch.setattr(report_failure, "Mailer", FakeMailer)
    monkeypatch.setattr(report_failure, "load_config", lambda: {})
    monkeypatch.setattr(report_failure, "journal_tail",
                        lambda unit: "Traceback: MissingSecret GMAIL_APP_PASSWORD")
    return FakeMailer


class TestTheNotice:
    def test_it_names_the_unit_and_carries_the_journal_tail(self, mailer):
        assert report_failure.main(["internship-ingest.service"]) == 0
        (message,) = mailer.last.sent
        assert "internship-ingest.service" in message.subject
        assert "FAILED" in message.subject
        assert "MissingSecret" in message.text
        assert "MissingSecret" in message.html
        assert "journalctl --user -u internship-ingest.service" in message.text

    def test_no_argument_still_produces_a_notice(self, mailer):
        assert report_failure.main([]) == 0
        assert mailer.last.sent


class TestItNeverMakesThingsWorse:
    def test_a_send_failure_is_reported_and_swallowed(self, monkeypatch, capsys):
        """It runs inside a failure handler. Raising here produces a second
        failed unit and no more information than the first."""
        class Broken:
            def __init__(self, config):
                raise RuntimeError("SMTP is down too")

        monkeypatch.setattr(report_failure, "Mailer", Broken)
        monkeypatch.setattr(report_failure, "load_config", lambda: {})
        monkeypatch.setattr(report_failure, "journal_tail", lambda unit: "x")

        assert report_failure.main(["internship-digest.service"]) == 0
        assert "could not send" in capsys.readouterr().err

    def test_a_missing_journalctl_is_not_fatal(self, monkeypatch):
        def boom(*a, **kw):
            raise FileNotFoundError("journalctl")

        monkeypatch.setattr(subprocess, "run", boom)
        assert "could not read the journal" in report_failure.journal_tail("x.service")

    def test_the_journal_is_read_read_only(self, monkeypatch):
        seen = {}

        class Done:
            stdout, stderr = "log line", ""

        monkeypatch.setattr(subprocess, "run",
                            lambda cmd, **kw: seen.setdefault("cmd", cmd) and Done())
        report_failure.journal_tail("internship-ingest.service")
        assert seen["cmd"][:4] == ["journalctl", "--user", "-u",
                                   "internship-ingest.service"]
