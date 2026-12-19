"""SEEK Grad / GradConnection alert emails.

docs/plan.md s5 calls this the highest-value source: the alerts are already
filtered by degree and expected graduation year on their side, which is work
the classifier would otherwise have to do from prose.

Three things about the real template drive this parser, and all three
contradict the obvious approach:

1. **The links are not job links.** Every listing points at
   `au.gradconnection.com/track-link/<uuid>/?actor_id=<subscriber uuid>`. So
   there is no slug to key on, and a parser that looks for job URLs finds
   nothing at all. Identity comes from the content hash in
   src/parsers/links.py instead -- stable across sends by construction, which
   the track-link uuid may well not be.

2. **The anchor text is empty.** The title sits in an `<h2>` inside the link,
   and in `title="Apply to <job title>"` on the anchor itself. The attribute
   is the cleaner copy: it survives whatever markup the template wraps the
   heading in.

3. **`<tr class="each-campaign">` delimits each listing.** That class is the
   hook this parser hangs on. It is a semantic marker rather than a position,
   so it survives restyling in a way that "the third `<td>`" does not.

The employer comes from the logo's `alt="<Employer> logo"`, which is present
even though the employer name is also rendered as text -- accessibility
attributes are the most stable part of a marketing email.

`plain` is deliberately unused: the text/plain part of a real SEEK Grad alert
arrives with its merge fields unresolved ("Title: Campaigns_Count"), so it is
actively misleading rather than merely thin.
"""

from __future__ import annotations

import re
from datetime import date
from email.message import Message

from src.models import Job
from src.normalise import normalise_location
from src.parsers import mime
from src.parsers.base import ParsedListing, parse_closing_date, parse_salary, to_job

SOURCE = "gradconnection"

#: The listing delimiter. Everything else keys off this.
_CAMPAIGN_ROW = re.compile(
    r"<tr[^>]*\bclass\s*=\s*[\"'][^\"']*each-campaign[^\"']*[\"'][^>]*>",
    re.IGNORECASE,
)
_ANY_ANCHOR = re.compile(r"<a\b[^>]*>", re.IGNORECASE)
_LOGO_IMG = re.compile(r"<img\b[^>]*\balt\s*=\s*[\"'][^\"']*logo[^\"']*[\"'][^>]*>",
                       re.IGNORECASE)
_TITLE_PREFIX = "Apply to"
_LOGO_SUFFIX = re.compile(r"\s*logo\s*$", re.IGNORECASE)

_CLOSING_LINE = re.compile(r"closing\s*:?\s*\n?(?P<value>[^\n]*(?:\n[^\n]*)?)",
                           re.IGNORECASE)
#: "and", "5 other locations" -- modifiers, not the location itself.
_LOCATION_NOISE = re.compile(
    r"^(?:and|\+?\s*\d+\s*(?:other)?\s*(?:locations?)?|locations?|other)$",
    re.IGNORECASE,
)
_SALARY_LINE = re.compile(r"^\s*(?:\$|AU\$|from\s+\$)", re.IGNORECASE)


def _blocks(html: str) -> list[str]:
    """One HTML fragment per listing."""
    starts = [m.end() for m in _CAMPAIGN_ROW.finditer(html)]
    if not starts:
        return []
    bounds = starts + [len(html)]
    return [html[bounds[i]:bounds[i + 1]] for i in range(len(starts))]


def _title(block: str) -> str:
    """`title="Apply to X"` first, then the anchor's own text."""
    for tag in _ANY_ANCHOR.findall(block):
        label = mime.attr_label(tag, strip_prefix=_TITLE_PREFIX)
        if label:
            return label
    for _href, text in mime.anchors(block):
        if text:
            return text
    return ""


def _company(block: str, lines: list[str], title: str) -> str:
    """`alt="<Employer> logo"` first, then the line after the title."""
    for tag in _LOGO_IMG.findall(block):
        label = mime.attr_label(tag)
        if label:
            cleaned = _LOGO_SUFFIX.sub("", label).strip()
            if cleaned:
                return cleaned
    for i, line in enumerate(lines):
        if line == title and i + 1 < len(lines):
            return lines[i + 1]
    return lines[1] if len(lines) > 1 else ""


def _location(lines: list[str], title: str, company: str) -> str:
    """First line after the employer that resolves to a real location.

    "Canberra / and / 5 other locations" keeps only Canberra: the alert does
    not say what the other five are, and inventing `national` from "5 other"
    would flatter the location score for a job that may be nowhere near
    Sydney.
    """
    started = False
    for line in lines:
        if line in (title, company):
            started = True
            continue
        if not started or _LOCATION_NOISE.match(line) or _SALARY_LINE.match(line):
            continue
        if line.lower().startswith("closing"):
            break
        if normalise_location(line)[2] != "unknown":
            return line
    return ""


def _closing(block_text: str, today: date) -> date | None:
    """"Closing: 01:59 PM, 13th Aug 2026" -> 2026-08-13.

    Scoped to the closing line rather than the whole block, so a salary range
    or a "2027 program" in the title cannot be misread as a deadline.
    """
    found = _CLOSING_LINE.search(block_text)
    if not found:
        return None
    return parse_closing_date(found.group("value"), today)


def _salary(lines: list[str]) -> tuple[float | None, float | None]:
    for line in lines:
        if _SALARY_LINE.match(line):
            return parse_salary(line)
    return None, None


def parse(msg: Message, today: date | None = None) -> list[Job]:
    today = today or date.today()
    html, _plain = mime.bodies(msg)
    if not html:
        return []
    body = mime.drop_preheader(html)

    sent = mime.sent_date(msg)
    jobs: list[Job] = []
    seen: set[tuple[str, str]] = set()

    for block in _blocks(body):
        text = mime.strip_html(block)
        lines = [line.strip() for line in text.split("\n") if line.strip()]
        if not lines:
            continue

        title = _title(block) or lines[0]
        company = _company(block, lines, title)
        if not title:
            continue

        key = (company.lower(), title.lower())
        if key in seen:
            continue
        seen.add(key)

        url = next((href for href, _ in mime.anchors(block) if href), "")
        salary_min, salary_max = _salary(lines)

        listing = ParsedListing(
            title=title,
            company=company,
            location=_location(lines, title, company),
            url=url,
            snippet=text[:400].strip(),
            closing_date=_closing(text, today),
            posted_date=sent,
            salary_min=salary_min,
            salary_max=salary_max,
        )
        job = to_job(listing, SOURCE, today)
        if job is not None:
            jobs.append(job)

    return jobs
