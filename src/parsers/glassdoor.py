"""Glassdoor job alert emails.

Built 2026-10-18 against 84 real messages. The design notes' 2026-08-20 verdict was
"do not build yet": the only alert was a saved search for "Audio Engineer
Intern", which Glassdoor matched on "Engineer" alone. I re-scoped it, and
from 11 Sep the label carries two daily alerts, "Engineering Intern" and
"Engineering Internship" (Sydney). Glassdoor still matches loosely -- most of
each alert is senior IT, desktop support and AV work -- but that is what the
role and relevance gates are for, and the student roles in it (Equinix,
Anduril, Binance's accelerator program) reach nothing else here.

Three shapes reach the label, all from `noreply@glassdoor.com`:

* "Job alert: <search>" -- one listing per link, the bulk of the mail.
* "A, B and others are hiring in Sydney" -- the same alert, newer subject.
* "Your job search" -- recently viewed jobs and "jobs you might like", then
  community posts. The posts carry no job link, so they never parse.

So the gate is structural, as in prosple.py: a listing is a link to a
`jobListingId`. Each one is a single anchor wrapping the whole card:

    Equinix 3.8 ★ / Intern, Critical Facilities / Sydney / [salary] /
    [Easy Apply] / 3d

The location is genuinely absent on some cards (HCLTech's), so fields are
matched by SHAPE, the way the other parsers do it.

The URL is REBUILT from the id, never cleaned: the partner link carries
`uido`, `guid`, `ja` and `jrtk`, per-recipient identifiers every one. The
rebuilt form could not be checked from a script (Glassdoor answers 403 to
anything that is not a browser).

Salary: Glassdoor marks each figure "Employer Est." or "Glassdoor Est.". Only
the employer's is stored. The other is Glassdoor's prediction, and docs/plan.md
s8.2 forbids ranking a predicted salary as if it were stated.
"""

from __future__ import annotations

import html as html_module
import re
from datetime import date, timedelta
from email.message import Message

from src.models import Job
from src.parsers import mime
from src.parsers.base import ParsedListing, parse_salary, to_job

SOURCE = "glassdoor"

_SENDER = "@glassdoor.com"

#: One card: the anchor and everything inside it. Cards nest tables, never
#: another anchor, so the lazy match ends at the card's own </a>.
_CARD = re.compile(
    r"<a\b[^>]*\bhref\s*=\s*[\"']([^\"']*jobListingId=(\d+)[^\"']*)[\"'][^>]*>(.*?)</a\s*>",
    re.IGNORECASE | re.DOTALL,
)
_RATING = re.compile(r"\s*\d(?:\.\d)?\s*★\s*$")
_SALARY = re.compile(r"\$\s?[\d.,]+\s*[kK]?", re.IGNORECASE)
_EMPLOYER_EST = re.compile(r"employer\s+est", re.IGNORECASE)
_EASY_APPLY = re.compile(r"^easy\s+apply$", re.IGNORECASE)
_AGE = re.compile(r"^(?:just\s+posted|(\d{1,3})\s*([hdm])\+?)$", re.IGNORECASE)

URL = "https://www.glassdoor.com.au/job-listing/j?jl={id}"


def _posted(age: str, sent: date | None) -> date | None:
    """'3d' -> sent - 3 days. '15h' and 'Just posted' -> sent. '30d+' -> None:
    the plus means "at least", and a floor is not a date."""
    if sent is None:
        return None
    found = _AGE.match(age.strip())
    if not found:
        return None
    if found.group(1) is None:
        return sent
    if age.strip().endswith("+"):
        return None
    n, unit = int(found.group(1)), found.group(2).lower()
    if unit == "d":
        return sent - timedelta(days=n)
    if unit == "m":                       # months, as Glassdoor writes "1m"
        return None
    return sent                           # hours


def _salary(line: str) -> tuple[float | None, float | None, str]:
    """Employer-stated figures only. '$55K - $60K' is annual; a bare '$34'
    has no K and no period, and at that size it can only be an hourly rate
    -- stored without a period it would rank as a $34 salary."""
    if not _EMPLOYER_EST.search(line):
        return None, None, ""
    low, high = parse_salary(line)
    if low is None:
        return None, None, ""
    period = "year" if re.search(r"\d\s*[kK]\b", line) else ("hour" if low < 1000 else "")
    return low, high, period


def _fields(lines: list[str]) -> dict:
    """company, title, location, salary and age from one card's lines."""
    out = {"company": "", "title": "", "location": "", "salary": (None, None, ""),
           "age": ""}
    rest: list[str] = []
    for line in lines:
        if _EASY_APPLY.match(line):
            continue
        if _AGE.match(line):
            out["age"] = line
            continue
        if _SALARY.search(line) and "est" in line.lower():
            out["salary"] = _salary(line)
            continue
        rest.append(line)
    if rest:
        out["company"] = _RATING.sub("", rest[0]).strip()
    if len(rest) > 1:
        out["title"] = rest[1]
    if len(rest) > 2:
        out["location"] = rest[2]
    return out


def parse(msg: Message, today: date | None = None) -> list[Job]:
    today = today or date.today()
    if _SENDER not in str(msg.get("From") or "").lower():
        return []
    html, _plain = mime.bodies(msg)
    if not html:
        return []
    sent = mime.sent_date(msg)

    jobs: list[Job] = []
    seen: set[str] = set()
    for _href, listing_id, inner in _CARD.findall(html):
        lines = mime.text_lines(inner)
        fields = _fields(lines)
        title, company = fields["title"], fields["company"]
        if not title or not company:
            continue
        # Glassdoor repeats a job inside one email (alert + "similar jobs")
        # and re-issues the same job under a NEW id from one day to the next
        # (LAB3, 1010219034084 and ...085). The id handles the first; content
        # matching in src/dedupe.py the second.
        key = f"{company.lower()}|{title.lower()}"
        if listing_id in seen or key in seen:
            continue
        seen.update((listing_id, key))

        low, high, period = fields["salary"]
        listing = ParsedListing(
            native_id=listing_id,
            title=html_module.unescape(title),
            company=html_module.unescape(company),
            location=fields["location"],
            url=URL.format(id=listing_id),
            # Deliberately NOT the alert's name. The description is
            # classifier input, and "Job alert: Engineering Internship" made
            # rolelevel read "internship" into every card -- "VP of Growth" at
            # Sitemate became a student role, 50 of 90 listings with it.
            snippet="",
            # No age on the card: the send date is the best there is. An
            # age that is only a floor ("30d+", "1m") stays None -- see
            # _posted -- rather than reading as posted the day it was sent.
            posted_date=_posted(fields["age"], sent) if fields["age"] else sent,
            salary_min=low,
            salary_max=high,
            salary_period=period,
        )
        job = to_job(listing, SOURCE, today)
        if job is not None:
            jobs.append(job)
    return jobs
