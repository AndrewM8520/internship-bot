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
    # A developer shell that happens to carry the container variable must not
    # flip these tests onto the log-file path.
    monkeypatch.delenv(report_failure.LOG_FILE_ENV, raising=False)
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

    def test_log_lines_are_escaped_in_the_html(self, mailer, monkeypatch):
        monkeypatch.setattr(report_failure, "journal_tail",
                            lambda unit: "smtplib.SMTPAuthenticationError <535>")
        report_failure.main(["internship-digest.service"])
        (message,) = mailer.last.sent
        assert "&lt;535&gt;" in message.html
        assert "<535>" not in message.html


class TestInTheContainer:
    """deploy/container-run.sh sets INTERNSHIP_LOG_FILE to the log it appended
    the failed run to. There is no journalctl inside the container, so the
    tail must come from that file and the "how to look" lines must not send
    the reader to a journal that does not exist."""

    @pytest.fixture
    def log_file(self, tmp_path):
        path = tmp_path / "internship-ingest.log"
        lines = [f"2026-09-26T07:30:{i:02d}+1000 line {i}" for i in range(40)]
        lines.append("2026-09-26T07:31:00+1000 === internship-ingest exit 1")
        path.write_text("\n".join(lines) + "\n")
        return path

    def test_the_tail_comes_from_the_file_not_the_journal(
            self, mailer, monkeypatch, log_file):
        def no_journal(unit):
            raise AssertionError("journalctl must not be consulted")

        monkeypatch.setattr(report_failure, "journal_tail", no_journal)
        monkeypatch.setenv(report_failure.LOG_FILE_ENV, str(log_file))

        assert report_failure.main(["internship-ingest"]) == 0
        (message,) = mailer.last.sent
        assert "=== internship-ingest exit 1" in message.text
        assert "line 39" in message.text
        assert "line 16" in message.text          # the 25th line from the end
        assert "line 15\n" not in message.text   # the 26th
        assert "line 0\n" not in message.text
        assert str(log_file) in message.text
        assert "journalctl" not in message.text
        assert "systemctl" not in message.text
        assert "docker logs" in message.text

    def test_a_missing_log_file_is_not_fatal(self, mailer, monkeypatch, tmp_path):
        monkeypatch.setenv(report_failure.LOG_FILE_ENV,
                           str(tmp_path / "never-written.log"))
        assert report_failure.main(["internship-ingest"]) == 0
        (message,) = mailer.last.sent
        assert "could not read" in message.text
        assert "FileNotFoundError" in message.text

    def test_an_empty_variable_means_systemd(self, mailer, monkeypatch):
        monkeypatch.setenv(report_failure.LOG_FILE_ENV, "")
        report_failure.main(["internship-ingest.service"])
        (message,) = mailer.last.sent
        assert "MissingSecret" in message.text
        assert "journalctl --user -u internship-ingest.service" in message.text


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
