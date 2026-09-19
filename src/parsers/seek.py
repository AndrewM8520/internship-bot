"""Seek job alert emails.

PLAN.md s5 recommends several NARROW saved searches over one broad alert, and
the fixtures bear that out: the subject names the saved search
("1 new job for engineering internship in Sydney CBD…"), so the alert itself
is already the filter.

Two structural facts drive this parser:

1. **Every link is a HubSpot tracker** (`email.s.seek.com.au/uni/ss/c/u001.…`)
   with an opaque, per-send token. Seek's real job ids -- the ones
   src/parsers/links.py knows how to read out of `seek.com.au/job/<digits>`
   -- never appear in the mail at all. So identity falls back to the content
   hash, exactly as it does for SEEK Grad.

2. **One alert carries two kinds of listing.** The new match the alert is
   actually about, and a "Jobs you may have missed" block underneath. Both
   are real listings and both are parsed; the second kind is where the
   `Posted on 3 Aug 2026` line comes from.

Seek states salary as free text ("$65,000 – $75,000 per year", "Weekly rate
of $1,180.22 + 16.5% Super"). Only the plain annual range is taken -- see
_salary().
"""

from __future__ import annotations

import re
from datetime import date
from email.message import Message

from src.models import Job
from src.normalise import normalise_location
from src.parsers import mime
from src.parsers.base import (
    ParsedListing,
    is_job_alert,
    parse_posted_date,
    parse_salary,
    to_job,
)

SOURCE = "seek"

#: Alerts come from jobmail@s.seek.com.au; welcome mail and verification
#: codes come from noreply@seek.com.au. Without this gate the welcome email
#: yields four "listings" such as "Start my search" at "Be seen with a SEEK
#: Profile".
_ALERT_SENDERS = ("jobmail@s.seek.com.au", "@s.seek.com.au")
_ALERT_SUBJECT = re.compile(r"\bnew\s+jobs?\s+for\b|\bjob\s+alert\b", re.IGNORECASE)

#: Anchor text that is chrome rather than a job title.
_CHROME = re.compile(
    r"^(?:explore\s+now|view\s+all|see\s+all|find\s+out|download|edit\s+this|"
    r"unsubscribe|privacy|contact\s+us|sign\s+in|log\s+in|update\s+your|"
    r"manage|how\s+to\s+make|search\s+jobs|saved\s+search|view\s+job|apply)\b",
    re.IGNORECASE,
)
_POSTED = re.compile(r"posted\s+on\s+(?P<value>[^\n]+)", re.IGNORECASE)
_SALARY_LINE = re.compile(r"\$\s?\d", re.IGNORECASE)
#: "Weekly rate of $1,180.22 + 16.5% Super" is not an annual figure, and
#: storing it as salary_min would make it look like a $1,180 salary.
_NON_ANNUAL = re.compile(r"\b(?:per\s+(?:hour|day|week|fortnight|month)|hourly|"
                         r"weekly|daily|fortnightly|monthly|/\s*(?:hr|hour|day|wk))\b",
                         re.IGNORECASE)
_NOISE = re.compile(
    r"^(?:matches\s+your\s+preference|jobs\s+you\s+may\s+have\s+missed|"
    r"take\s+your\s+next|your\s+destination|featured|new)\b",
    re.IGNORECASE,
)


def _keep(href: str, text: str) -> bool:
    return bool(text) and len(text) > 6 and not _CHROME.match(text)


def _salary(lines: list[str]) -> tuple[float | None, float | None]:
    for line in lines:
        if _SALARY_LINE.search(line):
            if _NON_ANNUAL.search(line):
                return None, None
            return parse_salary(line)
    return None, None


def _fields(lines: list[str], title: str,
            today: date | None = None) -> tuple[str, str, date | None]:
    """(company, location, posted) from the lines under a title.

    Order in both Seek block shapes is company, then optionally
    `Posted on <date>`, then location. Location is identified by resolving it
    rather than by position, because the two shapes differ.
    """
    company = ""
    location = ""
    posted = None

    for line in lines:
        if line == title or _NOISE.match(line):
            continue

        found = _POSTED.search(line)
        if found:
            posted = parse_posted_date(found.group("value"), today or date.today())
            continue
        if _SALARY_LINE.search(line):
            continue
        if not location and normalise_location(line)[2] != "unknown":
            location = line
            continue
        if not company:
            company = line

    return company, location, posted


def parse(msg: Message, today: date | None = None) -> list[Job]:
    today = today or date.today()
    if not is_job_alert(msg, senders=_ALERT_SENDERS, subject=_ALERT_SUBJECT):
        return []

    html, _plain = mime.bodies(msg)
    if not html:
        return []
    body = mime.drop_preheader(html)
    sent = mime.sent_date(msg)

    jobs: list[Job] = []
    seen: set[tuple[str, str]] = set()

    for href, title, block in mime.anchor_blocks(body, _keep):
        lines = [ln.strip() for ln in mime.strip_html(block).split("\n") if ln.strip()]
        company, location, posted = _fields(lines, title, today)
        if not company:
            # Every genuine Seek listing names its employer on the line under
            # the title. No company means this anchor was chrome the pattern
            # list has not learned about yet.
            continue

        key = (company.lower(), title.lower())
        if key in seen:
            continue
        seen.add(key)

        salary_min, salary_max = _salary(lines)
        listing = ParsedListing(
            title=title,
            company=company,
            location=location,
            url=href,
            snippet="\n".join(lines[:6]),
            posted_date=posted or sent,
            salary_min=salary_min,
            salary_max=salary_max,
        )
        job = to_job(listing, SOURCE, today)
        if job is not None:
            jobs.append(job)

    return jobs
