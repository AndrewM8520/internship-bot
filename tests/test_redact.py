"""Fixtures get committed. Every one started as real mail to a real person."""

from urllib.parse import quote

import email as email_module
from pathlib import Path

import pytest

from dotenv import dotenv_values

from src.parsers.links import native_id, unwrap
from src.parsers.redact import PLACEHOLDER_ADDRESS, find_leaks, redact

#: A made-up inbox for the constructed message below. Gmail does not allow a
#: hyphen in a username, so this address cannot belong to anyone.
INBOX = "bot-inbox@gmail.com"

#: The committed fixtures are checked against the REAL inbox, read from the
#: gitignored .env so the address itself never enters the repo. dotenv_values
#: only reads the file; it does not load anything into os.environ, so the
#: no-credentials guarantee in conftest.py still holds. Without a .env (CI)
#: the made-up address stands in and only the generic checks have teeth.
RECIPIENT = (dotenv_values(Path(__file__).resolve().parent.parent / ".env")
             .get("GMAIL_ADDRESS") or INBOX)


def body_of(raw: bytes) -> str:
    """The DECODED body.

    redact() re-encodes text parts as quoted-printable, deliberately, so that
    fixtures keep exercising the decode path real mail takes. That means
    assertions have to decode too -- reading the wire form is exactly the
    mistake that let `otpToken` through in the first place.
    """
    msg = email_module.message_from_bytes(raw)
    parts = []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        payload = part.get_payload(decode=True)
        if payload:
            parts.append(payload.decode(
                part.get_content_charset() or "utf-8", errors="replace"))
    return "\n".join(parts)

DESTINATION = "https://au.gradconnection.com/employers/arup/jobs/arup-vacation-2027/"
WRAPPED = (f"https://click.gradconnection.com/CL0/{quote(DESTINATION, safe='')}"
           f"/1/0100019abcdefghijklmnopqrstuvwxyz012345")

RAW = (
    f"Delivered-To: {INBOX}\r\n"
    f"Received: by 2002:a05:6402 with SMTP id x12345; Wed, 12 Aug 2026\r\n"
    f"Return-Path: <bounce-987654@gradconnection.com>\r\n"
    f"DKIM-Signature: v=1; a=rsa-sha256; b=abcdefghijklmnop\r\n"
    f"From: GradConnection <alerts@gradconnection.com>\r\n"
    f"To: {INBOX}\r\n"
    f"Subject: 12 new engineering jobs\r\n"
    f"List-Unsubscribe: <https://gradconnection.com/unsub?email={quote(INBOX, safe='')}>\r\n"
    f"Content-Type: text/html; charset=utf-8\r\n"
    f"\r\n"
    f"<html><body>"
    f"<p>Hi {INBOX.split('@')[0]}, here are your jobs</p>"
    f"<a href=\"{WRAPPED}\">Engineering Vacation Program</a>"
    f"<a href=\"https://gradconnection.com/manage?e={quote(INBOX, safe='')}\">Settings</a>"
    f"</body></html>"
).encode()


class TestRedact:
    def test_no_leaks_remain(self):
        assert find_leaks(redact(RAW, INBOX), INBOX) == []

    def test_inbox_address_is_gone_everywhere(self):
        out = redact(RAW, INBOX)
        assert INBOX.encode() not in out
        assert quote(INBOX, safe="").encode() not in out
        assert INBOX.split("@")[0].encode() not in out

    def test_routing_headers_are_dropped(self):
        out = redact(RAW, INBOX)
        assert b"Delivered-To:" not in out
        assert b"Received:" not in out
        assert b"Return-Path:" not in out
        assert b"DKIM-Signature:" not in out

    def test_recipient_becomes_the_placeholder(self):
        assert PLACEHOLDER_ADDRESS.encode() in redact(RAW, INBOX)

    def test_sender_address_is_kept(self):
        """Parsers key off sender domains; flattening them would make the
        fixture unrepresentative."""
        assert b"alerts@gradconnection.com" in redact(RAW, INBOX)

    def test_subject_and_structure_survive(self):
        out = redact(RAW, INBOX)
        assert b"12 new engineering jobs" in out          # header, not encoded
        assert "Engineering Vacation Program" in body_of(out)

    def test_the_body_stays_quoted_printable(self):
        """A fixture re-encoded as base64 would stop exercising the decode
        path mime.bodies() takes on real mail."""
        msg = email_module.message_from_bytes(redact(RAW, INBOX))
        html = next(p for p in msg.walk() if p.get_content_type() == "text/html")
        assert html.get("Content-Transfer-Encoding", "").lower() == "quoted-printable"


class TestFixtureStaysUseful:
    def test_the_wrapper_shape_is_preserved(self):
        """A fixture with wrappers flattened would pass while the real parser
        failed -- unwrapping them is most of what links.py does."""
        assert "click.gradconnection.com/CL0/" in body_of(redact(RAW, INBOX))

    def test_the_per_send_token_is_replaced(self):
        out = body_of(redact(RAW, INBOX))
        assert "0100019abcdefghijklmnopqrstuvwxyz012345" not in out
        assert "REDACTED-TRACKING-TOKEN" in out

    def test_the_destination_still_unwraps_to_a_usable_id(self):
        out = body_of(redact(RAW, INBOX))
        wrapped = next(
            line for line in out.split('"') if line.startswith("https://click.")
        )
        assert unwrap(wrapped) == DESTINATION
        assert native_id(wrapped) == "arup-vacation-2027"

    def test_legitimate_slugs_are_not_mistaken_for_tokens(self):
        raw = (b'Content-Type: text/html\n\n'
               b'<a href="https://au.gradconnection.com/jobs/arup-vacation-program-2027/">x</a>')
        assert "arup-vacation-program-2027" in body_of(redact(raw, INBOX))


class TestTokensTheUrlPatternMissed:
    """Both shapes were found in committed fixtures on 2026-12-22."""

    SPACED = (b'Content-Type: text/html\n\n<a href="https://www.glassdoor.com.au/'
              b'job-listing/api/rjtRedirect?keywords=mechanical intern&amp;'
              b'JAK=abcDEF123:ghiJKL456&amp;key=mnoPQR:stuVWX789">x</a>')
    BARE = (b'Content-Type: text/html\n\n<a href="https://www.linkedin.com/comm/'
            b'jobs/view/4438027254?trk=x&amp;' + b"AQHabc123_-" * 6 + b'=">x</a>')

    @pytest.mark.parametrize("raw", [SPACED, BARE], ids=["after-a-space", "bare-token"])
    def test_the_leak_check_sees_it_and_redaction_removes_it(self, raw):
        assert find_leaks(raw, "") != []
        assert find_leaks(redact(raw, ""), "") == []

    def test_everything_after_the_space_is_redacted(self):
        out = body_of(redact(self.SPACED, ""))
        assert "abcDEF123" not in out and "stuVWX789" not in out

    def test_the_job_id_survives(self):
        assert "/jobs/view/4438027254" in body_of(redact(self.BARE, ""))


class TestNoInbox:
    def test_redaction_works_without_knowing_the_address(self):
        out = redact(RAW, "")
        assert b"Delivered-To:" not in out
        # Personal-domain addresses are still caught by the generic sweep.
        assert INBOX.encode() not in out


class TestCommittedFixtures:
    """Every .eml in the repo is real mail that was sent to a real person.

    This runs over what is actually on disk rather than over a constructed
    example, because the leak that got through -- `otpToken` surviving inside
    a quoted-printable body -- was invisible to every test that built its own
    input. Newly captured fixtures are covered the moment they are added.
    """

    FIXTURES = sorted(
        (Path(__file__).parent / "fixtures" / "email").rglob("*.eml")
    )

    def test_there_are_fixtures_to_check(self):
        assert self.FIXTURES, "no email fixtures found"

    @pytest.mark.parametrize("path", FIXTURES, ids=lambda p: f"{p.parent.name}/{p.name}")
    def test_no_leaks(self, path):
        assert find_leaks(path.read_bytes(), RECIPIENT) == []

    @pytest.mark.parametrize("path", FIXTURES, ids=lambda p: f"{p.parent.name}/{p.name}")
    def test_no_recipient_address_anywhere(self, path):
        raw = path.read_bytes()
        assert RECIPIENT.encode() not in raw
        assert RECIPIENT.split("@")[0].encode() not in raw
