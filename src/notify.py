"""Outbound email. The only module in the project that SENDS anything.

Kept separate from src/digest.py so that composing a digest and delivering it
are independently testable: every test in this project runs offline, and the
way that is guaranteed is that nothing calls send() without an explicit
transport. `--dry-run` is not a flag that skips a send, it is a different
Mailer.

Sends through the same Gmail account the alerts arrive at, over SMTP with the
app password already in .env. No extra credential, no third-party service.
"""

from __future__ import annotations

import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formataddr, formatdate

from src.config import Config

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465          # implicit TLS


@dataclass
class Message:
    subject: str
    html: str
    text: str

    def as_email(self, sender: str, to: str) -> EmailMessage:
        msg = EmailMessage()
        msg["Subject"] = self.subject
        msg["From"] = formataddr(("internship-bot", sender))
        msg["To"] = to
        msg["Date"] = formatdate(localtime=True)
        # Plain text first, HTML as the alternative: a mail client that shows
        # the text part is a fine outcome here, since the digest is a list.
        msg.set_content(self.text)
        msg.add_alternative(self.html, subtype="html")
        return msg


class Mailer:
    """Sends over SMTP."""

    #: Callers that record "this has been sent" key off this. See
    #: DryRunMailer for why it has to be a property of the transport.
    dry_run = False

    def __init__(self, config: Config):
        from src.ingest.gmail import app_password

        self.sender = Config.secret("GMAIL_ADDRESS")
        self.password = app_password()
        self.to = Config.secret("DIGEST_TO", required=False) or self.sender
        self.host = config.get("digest.smtp_host", SMTP_HOST)
        self.port = int(config.get("digest.smtp_port", SMTP_PORT))
        self.sent: list[Message] = []

    def send(self, message: Message) -> None:
        email_message = message.as_email(self.sender, self.to)
        with smtplib.SMTP_SSL(self.host, self.port, timeout=30) as smtp:
            smtp.login(self.sender, self.password)
            smtp.send_message(email_message)
        self.sent.append(message)


@dataclass
class DryRunMailer:
    """Prints instead of sending. Used by --dry-run and by every test.

    `dry_run = True` is load-bearing, not decoration. src/digest.py records
    each urgent alert in `alerts_sent` so it never fires twice -- and the
    first version recorded them regardless of transport, so a single
    `--dry-run-email` marked four real deadlines as already-notified and the
    genuine send that followed found nothing to do. A preview that suppresses
    the thing it is previewing is worse than no preview.
    """

    to: str = "(dry run)"
    dry_run: bool = True
    sent: list[Message] = field(default_factory=list)

    def send(self, message: Message) -> None:
        self.sent.append(message)
        print()
        print("=" * 78)
        print(f"  SUBJECT  {message.subject}")
        print("=" * 78)
        print(message.text)
        print("=" * 78)
        print("  (dry run — nothing was sent)")
