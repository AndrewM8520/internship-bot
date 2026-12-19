"""Prosple recommendation emails.

`docs/design-notes.md` recorded that Prosple "has never sent a job alert -- only account
and marketing mail". That was wrong, and the way it was wrong is the whole
design of this parser: **Prosple sends listings under marketing subject lines,
from a marketing sender.** "Hey Andrew, ready to land your dream role?" carries
ten jobs; "Hey Andrew, Get started with employers!" carries none. Both come
from `richard.mckeon@prosple.com`.

So neither discriminator the other parsers use is available here:

* **Sender** is what `seek.py` and `linkedin.py` gate on. Useless here -- the
  listings and the pure marketing share one From address.
* **Subject** is the fallback in `base.is_job_alert`. Worse than useless: the
  subject lines that sound most like alerts are not the ones with jobs in them.

The gate is therefore structural, the way `gradconnection.py` hangs off
`<tr class="each-campaign">`: a message is an alert if it links to
`au.prosple.com/graduate-employers/<employer>/jobs-internships/<slug>`. That is
a fact about the message rather than a claim by its sender. Checked against all
eight real messages, it selects exactly the four that carry listings. If the
template ever changes, the message reports as `empty` in the run summary --
the parser-rot signal docs/design-notes.md describes -- rather than silently inventing
listings out of the footer.

Two things make this the most valuable email source in the project:

1. **It states closing dates**, on every listing. Before this source there were
   20 in the whole store, and `closing_urgency` is the second-heaviest scoring
   weight.
2. **It reaches employers nothing else here can.** WSP is on the watchlist and
   answers Phase 9's careers-page check with a bot wall; its listings arrive
   here anyway.

Every link is a customer.io wrapper whose base64 payload is JSON, not a URL --
see `links._try_base64_json`. Without that rung the stored URL would be the
wrapper, `email_id` (the SUBSCRIBER's id) and all.
"""

from __future__ import annotations

import re
from datetime import date
from email.message import Message

from src.models import Job
from src.parsers import mime
from src.parsers.base import (
    ParsedListing,
    parse_closing_date,
    parse_salary,
    salary_period,
    to_job,
)
from src.parsers.links import unwrap

SOURCE = "prosple"

#: The listing delimiter. `jobs-internships` is Prosple's real path segment;
#: `jobs` and `opportunities` are accepted because the site serves both.
_JOB_PATH = re.compile(
    r"/graduate-employers/[^/]+/(?:jobs-internships|jobs|opportunities)/[^/?#]+",
    re.IGNORECASE,
)

#: "Applications close 16 Aug" until November 2026; "Apply by 31 December
#: 2026" since (first seen 15 Nov). Missing the new wording cost every
#: Prosple deadline for a month, and worse, the deadline line was read as
#: the LOCATION: the new template states no location at all, so the first
#: unrecognised line was taken for one.
_CLOSING_LINE = re.compile(r"^(?:applications?\s+close|apply\s+by)\b", re.IGNORECASE)
#: A figure is only ever read off a line that opens with a currency.
_SALARY_LINE = re.compile(r"^\s*(?:\$|AUD\b|AU\$|A\$)", re.IGNORECASE)

#: The LAST listing's block runs to the end of the document, so it picks up
#: the footer. Everything from here on is chrome, not listing data.
_FOOTER = re.compile(
    r"^(?:more\s+internships|see\s+more|more\s+jobs|we\s+help\s+you|about\s+us|"
    r"copyright|to\s+customise|privacy\s+policy|unsubscribe)\b",
    re.IGNORECASE,
)


def _is_job_link(href: str) -> bool:
    return bool(_JOB_PATH.search(unwrap(href)))


def _job_key(href: str) -> str:
    """The slug, used only to group this job's several anchors together."""
    found = _JOB_PATH.search(unwrap(href))
    return found.group(0).lower() if found else ""


#: The badge on a sponsored card. Never listing data.
_PROMOTED = re.compile(r"^\W*promoted\W*$", re.IGNORECASE)


def _fields(lines: list[str], company: str = ""
            ) -> tuple[str, str, tuple[float | None, float | None], str, str]:
    """(title, location, salary, period, closing text) from a detail block.

    The order Prosple renders is title, location, salary, closing -- but the
    location is genuinely absent on some listings (Shell's has none), so the
    fields are matched by SHAPE rather than by position. Reading the fourth
    line as the deadline would make Shell's salary its closing date.

    Since the November 2026 template a card repeats its employer inside the
    block and states no location, so the employer line is skipped: read as
    the first unrecognised line it became the location ("Readygrad").
    """
    title = lines[0] if lines else ""
    location = closing = period = ""
    salary: tuple[float | None, float | None] = (None, None)

    for line in lines[1:]:
        if _FOOTER.match(line):
            break
        if _CLOSING_LINE.match(line):
            closing = line
            break                      # nothing after the deadline is listing data
        if _SALARY_LINE.match(line):
            salary = parse_salary(line)
            period = salary_period(line)
            continue
        if not location and line != company and line != title:
            location = line

    return title, location, salary, period, closing


def parse(msg: Message, today: date | None = None) -> list[Job]:
    today = today or date.today()
    html, _plain = mime.bodies(msg)
    if not html:
        return []
    body = mime.drop_preheader(html)
    sent = mime.sent_date(msg)

    blocks = mime.anchor_blocks(body, lambda href, _text: _is_job_link(href))

    # Each listing is linked three times -- logo, employer name, then title --
    # and the logo's block is empty. So collect every block under the job's
    # slug and take the employer from the single-line one and the fields from
    # the richest, rather than trusting position. Same shape as linkedin.py.
    order: list[str] = []
    found: dict[str, dict] = {}
    for href, anchor_text, block in blocks:
        key = _job_key(href)
        if not key:
            continue
        lines = mime.text_lines(block)
        lines = [ln for ln in lines if not _PROMOTED.match(ln)]
        entry = found.setdefault(
            key, {"href": href, "company": "", "title": "", "lines": []}
        )
        if key not in order:
            order.append(key)
        # A block that is exactly its own anchor text is the employer link --
        # and, on a PROMOTED card, the second such block is the title. Those
        # cards link the title on its own and put the details under a fourth
        # link whose block opens "( Promoted)", which was being read as the
        # title: Woodside's 2027 Engineering Internship Program was stored,
        # and shown, as a job called "( Promoted)".
        if anchor_text and lines == [anchor_text]:
            if not entry["company"]:
                entry["company"] = anchor_text
            elif not entry["title"] and anchor_text != entry["company"]:
                entry["title"] = anchor_text
        if len(lines) > len(entry["lines"]):
            entry["lines"] = lines
            entry["href"] = href

    jobs: list[Job] = []
    for key in order:
        entry = found[key]
        lines = entry["lines"]
        if entry["title"] and (not lines or lines[0] != entry["title"]):
            lines = [entry["title"]] + lines
        title, location, (salary_min, salary_max), period, closing = _fields(
            lines, entry["company"])
        if not title:
            continue

        listing = ParsedListing(
            title=title,
            company=entry["company"],
            location=location,
            url=entry["href"],
            snippet="\n".join(entry["lines"][:6]),
            # Scoped to the "Applications close ..." line. Handed the whole
            # block instead, parse_closing_date would read the "2026/27" in a
            # program title as a date.
            # Against the day it was SENT: "Apply by 30 November" read in a
            # December backlog is this year's November, not next year's.
            closing_date=parse_closing_date(closing, sent or today) if closing else None,
            posted_date=sent,
            salary_min=salary_min,
            salary_max=salary_max,
            salary_period=period,
        )
        job = to_job(listing, SOURCE, today)
        if job is not None:
            jobs.append(job)

    return jobs
