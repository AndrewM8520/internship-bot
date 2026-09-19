"""The shared parser contract: one listing scraped out of one email.

Every email parser produces `ParsedListing` objects and hands them to
`to_job()`. That split matters for two reasons:

1. `src/ingest/adzuna.py:parse_job` hand-rolls the normalise step. Repeating
   that across five email parsers would mean five places to update when
   NORM_VERSION changes, and five chances to forget one -- which shows up as
   silent dedup failure, not as an error.
2. `description_is_complete=False` is set HERE, unconditionally, rather than
   being each parser's job to remember. Alert emails carry a teaser, never the
   full listing text. If a parser ever set it True, src/eligibility.py would
   start inferring `open` from the absence of year-level language in a
   paragraph that was truncated by the sender -- the exact failure mode the
   classifier's docstring exists to prevent.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from src.models import Job
from src.normalise import (
    NORM_VERSION,
    normalise_company,
    normalise_location,
    resolve_location,
    normalise_title,
)
from src.parsers.links import clean as clean_url
from src.parsers.links import native_id

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_REL_DAYS = re.compile(
    r"clos\w*\s+(?:in\s+)?(?:the\s+)?(?:next\s+)?(\d{1,3})\s+day", re.IGNORECASE
)
_REL_WEEKS = re.compile(
    r"clos\w*\s+(?:in\s+)?(?:the\s+)?(?:next\s+)?(\d{1,2})\s+week", re.IGNORECASE
)
_REL_WORD = re.compile(r"clos\w*\s+(today|tomorrow)\b", re.IGNORECASE)
_DAYS_LEFT = re.compile(r"(\d{1,3})\s+days?\s+(?:left|remaining|to (?:go|apply))",
                        re.IGNORECASE)

# "14 September 2026", "14 Sep", "Sep 14, 2026"
_DMY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([a-z]{3,9})\.?(?:\s+(\d{4}))?\b", re.IGNORECASE
)
_MDY = re.compile(
    r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b", re.IGNORECASE
)
# 30/09/2026, 30-09-26. Day-first: this is an Australian data set.
_NUMERIC = re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\b")
_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")


@dataclass
class ParsedListing:
    """One job as it appears in an alert email. Pre-normalisation."""

    native_id: str = ""
    title: str = ""
    company: str = ""
    location: str = ""
    url: str = ""
    snippet: str = ""
    closing_date: date | None = None
    posted_date: date | None = None
    #: Only ever set from a salary the LISTING states. PLAN.md s5/s8.2: an
    #: estimated figure must never be ranked as if it were stated, so email
    #: parsers leave salary_is_estimated False by construction -- an alert
    #: showing "$60,000 - $70,000" is quoting the employer, not predicting.
    salary_min: float | None = None
    salary_max: float | None = None
    #: "" | "year" | "hour" -- see Job.salary_period.
    salary_period: str = ""


#: The amount is introduced by `$` or by a currency code. Prosple writes
#: "AUD 66,000 / Year" with no dollar sign at all, so a `$`-only pattern found
#: no salary in any of its listings.
#:
#: The `k` suffixes are CAPTURED, not skipped, because "$60k" has to be told
#: apart from "$60" by more than the presence of the letter somewhere in the
#: line -- see parse_salary.
_SALARY = re.compile(
    r"(?:\$|\bAUD\b|\bAU\$|\bA\$)\s?([\d,]+(?:\.\d+)?)\s*(k\b)?"
    r"(?:\s*(?:-|–|to)\s*(?:\$|\bAUD\b)?\s?([\d,]+(?:\.\d+)?)\s*(k\b)?)?",
    re.IGNORECASE,
)

#: How the figure is expressed. Checked against the whole line, because the
#: period sits after the amount ("AUD 38 / hourly", "$35 per hour").
_HOURLY = re.compile(r"(?:/|per\s+|an?\s+)\s*(?:hour|hr|hourly)\b", re.IGNORECASE)
_ANNUAL = re.compile(r"(?:/|per\s+|a\s+)\s*(?:year|yr|annum|annual(?:ly)?)\b|\bp\.?a\.?\b",
                     re.IGNORECASE)


def salary_period(text: str) -> str:
    """'AUD 38 / hourly' -> 'hour'. 'AUD 66,000 / Year' -> 'year'. Else ''.

    "" means the listing did not say, which is not the same as annual --
    src/score.py only skips the factor for an explicit "hour", so an
    unqualified figure is still ranked the way it always was.
    """
    if _HOURLY.search(text or ""):
        return "hour"
    if _ANNUAL.search(text or ""):
        return "year"
    return ""


def parse_salary(text: str) -> tuple[float | None, float | None]:
    """'$60,000 - $70,000' -> (60000.0, 70000.0). '$35/hr' -> (35.0, None).

    The thousands multiplier keys on a `k` attached to one of the AMOUNTS, not
    on the letter appearing anywhere in the string. Scanning the whole text
    turned "$700 per week" into 700,000 -- a stated figure off by three orders
    of magnitude, reaching the sheet and (with no period stated) scoring as a
    full-marks annual salary. "work", "week" and "weekend" all carry a k.

    A `k` on either end of a range applies to both, because "$60-70k" means
    what it looks like.
    """
    found = _SALARY.search(text or "")
    if not found:
        return None, None

    scale = 1000 if (found.group(2) or found.group(4)) else 1

    def number(raw: str | None) -> float | None:
        if not raw:
            return None
        try:
            value = float(raw.replace(",", ""))
        except ValueError:
            return None
        # "$60k" and "$60" in a salary context both mean 60,000; "$60,000k"
        # does not mean 60 million, so only a sub-1000 figure is scaled.
        return value * scale if value < 1000 else value

    return number(found.group(1)), number(found.group(3))


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _infer_year(month: int, day: int, today: date) -> date | None:
    """A date with no year means the next occurrence, not this calendar year.

    An alert received in December saying "closes 14 January" means next
    January. Defaulting to the current year would date the listing into the
    past, and src/score.py treats a past closing date as expired -- which
    would bury exactly the listing the urgent alert exists to surface.
    """
    for year in (today.year, today.year + 1):
        candidate = _safe_date(year, month, day)
        if candidate and candidate >= today - timedelta(days=14):
            return candidate
    return _safe_date(today.year, month, day)


def parse_posted_date(text: str, today: date | None = None) -> date | None:
    """A POSTED date: the most recent occurrence, never a future one.

    parse_closing_date rolls a year-less date FORWARD, which is right for a
    deadline and wrong for this: "Posted on 3 Aug", read in September, became
    3 August NEXT year -- a listing posted eleven months from now.
    """
    today = today or date.today()
    found = parse_closing_date(text, today)
    if found is None or found <= today:
        return found
    return _safe_date(found.year - 1, found.month, found.day) or found


def parse_closing_date(text: str, today: date | None = None) -> date | None:
    """Pull a closing date out of alert-email prose. None when absent.

    None is a real answer -- src/score.py drops closing_urgency from the
    weighted sum entirely when it is None, rather than scoring it as zero.
    Guessing here would be worse than admitting ignorance.
    """
    if not text:
        return None
    today = today or date.today()

    match = _REL_WORD.search(text)
    if match:
        return today if match.group(1).lower() == "today" else today + timedelta(days=1)

    for pattern, unit in ((_REL_DAYS, 1), (_REL_WEEKS, 7), (_DAYS_LEFT, 1)):
        match = pattern.search(text)
        if match:
            return today + timedelta(days=int(match.group(1)) * unit)

    # Each strategy FALLS THROUGH when its match is not a real date. These
    # used to `return _safe_date(...)`, so a US-order "9/30/2026" -- day 9,
    # month 30 -- returned None on the spot and the spelled-out "30 September"
    # later in the same text was never tried.
    match = _ISO.search(text)
    if match:
        found = _safe_date(*(int(g) for g in match.groups()))
        if found:
            return found

    match = _NUMERIC.search(text)
    if match:
        day, month, year = (int(g) for g in match.groups())
        if year < 100:
            year += 2000
        found = _safe_date(year, month, day)
        if found:
            return found

    for pattern, order in ((_DMY, "dmy"), (_MDY, "mdy")):
        for match in pattern.finditer(text):
            if order == "dmy":
                day_s, month_s, year_s = match.group(1), match.group(2), match.group(3)
            else:
                month_s, day_s, year_s = match.group(1), match.group(2), match.group(3)
            month = _MONTHS.get(month_s.lower()[:4]) or _MONTHS.get(month_s.lower()[:3])
            if not month:
                continue
            day = int(day_s)
            if year_s:
                return _safe_date(int(year_s), month, day)
            return _infer_year(month, day, today)

    return None


def is_job_alert(msg, *, senders: tuple[str, ...] = (),
                 subject: re.Pattern[str] | None = None) -> bool:
    """Is this message a job alert, or other mail sharing the same label?

    A Gmail label catches everything from a sender: welcome mail, verification
    codes, marketing. Those have anchors and headings too, so a parser aimed
    at "links with text under them" happily produces listings like
    "Start my search" at "Be seen with a SEEK Profile" -- junk that then gets
    scored, stored and shown in the digest.

    Gating on the sender is the cheap discriminator: SEEK sends alerts from
    `jobmail@s.seek.com.au` and account mail from `noreply@seek.com.au`.
    PLAN.md s5 rightly says not to ROUTE on sender -- that is the Gmail
    filter's job and it is why ingest queries by label. This is a different
    question, asked after routing, and the failure mode is benign: if a sender
    address changes, the subject pattern still passes it, and if both miss,
    the message shows up in the run report's `empty` column rather than
    silently vanishing.
    """
    from_header = str(msg.get("From") or "").lower()
    if any(sender.lower() in from_header for sender in senders):
        return True
    if subject is not None:
        from src.parsers.mime import decode_header_value
        return bool(subject.search(decode_header_value(msg.get("Subject"))))
    return False


def to_job(listing: ParsedListing, source: str, today: date) -> Job | None:
    """Normalise a ParsedListing into a Job. None if unusable.

    Same contract as adzuna.parse_job: a listing without a title or without
    any usable identity is dropped rather than stored half-formed.
    """
    title = (listing.title or "").strip()
    if not title:
        return None

    company = (listing.company or "").strip()
    company_norm = normalise_company(company)
    title_norm = normalise_title(title)

    url = clean_url(listing.url)
    identity = listing.native_id or native_id(
        listing.url,
        source=source,
        # No company means no content-hash fallback. h(source|""|"intern") is
        # generic enough to collide across unrelated employers, and a stage-1
        # source_id collision MERGES two different jobs into one row -- worse
        # than dropping the listing, because it is silent.
        company_norm=company_norm,
        title_norm=title_norm if company_norm else "",
    )
    if not identity:
        return None

    # The listing may overrule its own location field: "GHD New Zealand" via
    # Prosple states no location at all. See normalise.location_override.
    city, state, bucket = resolve_location(
        listing.location, title=title, company=company,
        description=listing.snippet or "",
    )

    return Job(
        source_ids=f"{source}:{identity}",
        title=title,
        company=company,
        location=(listing.location or "").strip(),
        url=url or listing.url,
        source=source,
        all_sources=source,
        description=(listing.snippet or "").strip(),
        company_norm=company_norm,
        title_norm=title_norm,
        location_city=city,
        location_state=state,
        location_bucket=bucket,
        norm_version=NORM_VERSION,
        # Never True for an email source. See the module docstring.
        description_is_complete=False,
        closing_date=listing.closing_date,
        posted_date=listing.posted_date,
        salary_min=listing.salary_min,
        salary_max=listing.salary_max,
        salary_period=listing.salary_period,
        # A figure printed in an alert is the employer's, not a model's.
        salary_is_estimated=False,
        first_seen=today,
        last_seen=today,
    )
