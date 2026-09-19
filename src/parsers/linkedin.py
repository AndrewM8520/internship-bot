"""LinkedIn job alert emails.

PLAN.md s5: alerts only, never scrape. Nothing in this module makes a network
request; it reads mail that LinkedIn sent, which carries no account risk.

Structurally the best of the email sources, for one reason: **the links are
real job URLs**, `linkedin.com/comm/jobs/view/4449738489`. That numeric id
survives cleaning, so LinkedIn listings get a genuine native id and match on
dedup stage 1 rather than falling back to a content hash the way SEEK Grad
and Seek have to.

The body is otherwise minimal. Each listing is:

    2026/27 Internship Pool
    Australian Energy Market Operator (AEMO) · Sydney, New South Wales, Australia
    27 school alumni

Company and location share one line, separated by a middot. There is no
closing date and no salary -- LinkedIn alerts carry neither, so both stay
None rather than being invented.
"""

from __future__ import annotations

import re
from datetime import date
from email.message import Message

from src.models import Job
from src.normalise import normalise_location
from src.parsers import mime
from src.parsers.base import ParsedListing, is_job_alert, to_job

SOURCE = "linkedin"

_ALERT_SENDERS = ("jobalerts-noreply@linkedin.com", "jobs-noreply@linkedin.com")
_ALERT_SUBJECT = re.compile(r"job alert|new jobs?|job(s)? for you", re.IGNORECASE)

_JOB_URL = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", re.IGNORECASE)
#: "Company · Sydney, New South Wales, Australia". LinkedIn uses U+00B7.
_COMPANY_LOCATION = re.compile(r"^(?P<company>.+?)\s*[··|]\s*(?P<location>.+)$")
#: Social proof and badges, not listing data.
#:
#: The one-word badges must be the WHOLE line. Anchored only at the start,
#: `new` also dropped "New Economy Minerals Jobs · Greater Perth Area" -- the
#: company line -- so the scan ran on into the email footer and stored a job
#: at the employer "Manage job alerts", located in "Unsubscribe · Help".
_BADGE = re.compile(
    r"^(?:\d+\s+(?:school\s+alumni|connections?|applicants?)\b.*"
    r"|actively\s+recruiting\b.*|be\s+an\s+early\s+applicant\b.*"
    r"|(?:promoted|easy\s+apply|viewed|new)\s*)$",
    re.IGNORECASE,
)
#: Where a card ends and the email's own furniture begins. Nothing after one
#: of these is about the listing, whatever shape it has.
_FOOTER = re.compile(
    r"^(?:see all jobs|manage job alerts|unsubscribe|this email was intended for)\b",
    re.IGNORECASE,
)


def _job_id(href: str) -> str:
    found = _JOB_URL.search(href or "")
    return found.group(1) if found else ""


def parse(msg: Message, today: date | None = None) -> list[Job]:
    today = today or date.today()
    if not is_job_alert(msg, senders=_ALERT_SENDERS, subject=_ALERT_SUBJECT):
        return []

    html, _plain = mime.bodies(msg)
    if not html:
        return []
    body = mime.drop_preheader(html)
    sent = mime.sent_date(msg)

    blocks = mime.anchor_blocks(body, lambda href, _text: bool(_job_id(href)))

    # Each listing is linked several times over -- logo, then title, then a
    # tracking pixel -- and consecutive links leave an EMPTY block between
    # them. So collect every block for an id and keep the richest, rather
    # than the first, which is reliably the logo's empty one.
    order: list[str] = []
    best: dict[str, dict] = {}
    for href, anchor_text, block in blocks:
        job_id = _job_id(href)
        lines = [ln.strip() for ln in mime.strip_html(block).split("\n") if ln.strip()]
        lines = [ln for ln in lines if not _BADGE.match(ln)]
        if job_id not in best:
            order.append(job_id)
            best[job_id] = {"href": href, "text": anchor_text, "lines": lines}
            continue
        current = best[job_id]
        if anchor_text and not current["text"]:
            current["text"] = anchor_text
            current["href"] = href
        if len(lines) > len(current["lines"]):
            current["lines"] = lines

    jobs: list[Job] = []
    for job_id in order:
        found = best[job_id]
        href, anchor_text, lines = found["href"], found["text"], found["lines"]

        for index, line in enumerate(lines):
            if _FOOTER.match(line):
                lines = lines[:index]
                break

        # "X is hiring" recommendation mail wraps the WHOLE card in one link,
        # so the anchor text is "Title\n\nCompany · Location\n\nEasy Apply".
        # Taken whole, that was the title: 27 stored rows, none of which could
        # merge with the same job from another source, and one filed under
        # the employer "Graduate Engineer".
        anchor_lines = [
            ln.strip() for ln in (anchor_text or "").split("\n")
            if ln.strip() and not _BADGE.match(ln.strip())
        ]
        title = anchor_lines[0] if anchor_lines else (lines[0] if lines else "")
        if not title:
            continue
        # The card's own lines first: when the anchor carried them, they are
        # the ones that belong to this title.
        lines = anchor_lines[1:] + [ln for ln in lines if ln not in anchor_lines]

        company, location = "", ""
        for line in lines:
            if line == title:
                continue
            found = _COMPANY_LOCATION.match(line)
            if found:
                company = found.group("company").strip()
                location = found.group("location").strip()
                break
            if not company:
                company = line

        # LinkedIn writes locations as "Sydney, New South Wales, Australia";
        # normalise_location reads that fine, but a bare country is noise.
        if location and normalise_location(location)[2] == "unknown":
            location = location if len(location) < 60 else ""

        listing = ParsedListing(
            native_id=job_id,
            title=title,
            company=company,
            location=location,
            # Rebuilt from the id rather than cleaned, which is only possible
            # because LinkedIn gives a real one. The emailed href carries
            # `savedSearchAuthToken` (account-scoped, would be written into
            # the Google Sheet) and `alertAction=markasviewed` (clicking the
            # stored link would mutate the alert). Stripping N tracking
            # params is a losing game; reconstructing is exact.
            url=f"https://www.linkedin.com/jobs/view/{job_id}",
            snippet="\n".join(lines[:6]),
            posted_date=sent,
        )
        job = to_job(listing, SOURCE, today)
        if job is not None:
            jobs.append(job)

    return jobs
