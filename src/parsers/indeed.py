"""Indeed job alert emails.

`docs/plan.md` s5: alerts only, never scrape. Nothing here makes a network request.

Two templates share the `src/indeed` label and both carry real listings, so
both are parsed:

**The daily alert** (`Subject: 2026/27 Student Engineer - Transit at Hatch`).
Each job is linked as `au.indeed.com/rc/clk/dl?jk=<id>&qd=…&rd=…`, so
`links.native_id` gets a genuine Indeed job id and these match on dedup stage 1
rather than by content hash.

The stored URL is **rebuilt** from that id rather than cleaned, exactly as
`linkedin.py` rebuilds its own. `qd` and `rd` survive `links.clean()`, and the
message itself says "This email contains secure links that are personalised to
you" -- those must not reach jobs.db and from there the Google Sheet.
Reconstructing is exact; chasing N tracking params is a losing game.

**The alert-activation mail** (`Subject: Your job alert for … is now active`),
sent once when a saved search is created. It contains a listing too, but every
link in it is an opaque `engage.indeed.com/f/a/<token>/…` wrapper with no
decodable destination -- so there is nothing to hang `anchor_blocks` on and no
id to extract. It is segmented on its "N new … in <location>" heading instead,
and identity falls back to `links.content_id`. That leaves the row with no URL
until it merges with the same job from a daily alert, which `dedupe.py` handles
(it fills an empty url from the row it merges in).

**Indeed states no closing date, ever.** `closing_date` is therefore set to
None explicitly rather than by omission, because the block DOES contain
`Posted on 11/8/2026` -- run `base.parse_closing_date` over it and that posting
date becomes a deadline. "1 day ago" is safe by luck rather than design
(`_DAYS_LEFT` wants "left"/"remaining"/"to go"), which is not a thing to rely
on later.
"""

from __future__ import annotations

import re
from datetime import date
from email.message import Message
from urllib.parse import urlencode

from src.models import Job
from src.parsers import mime
from src.parsers.base import ParsedListing, is_job_alert, to_job

SOURCE = "indeed"

_ALERT_SENDERS = ("donotreply@jobalert.indeed.com", "alert@indeed.com",
                  "noreply@indeed.com")
#: The daily alert's subject IS the listing -- "Mechanical Intern at Arup" --
#: so there is no alert vocabulary in it to match on. A bare `\bat\b` was the
#: attempt, and it accepts virtually every subject Indeed sends: with the
#: sender gate missing (an address change is the realistic trigger) every
#: receipt, verification and marketing mail would pass this gate, parse to
#: zero listings, and land in the `empty` column -- which is the parser-rot
#: signal the project relies on, so poisoning it costs the one warning there
#: is. The alert-shaped phrasings are enough; anything else is caught by the
#: sender.
_ALERT_SUBJECT = re.compile(
    r"job alert|new job|jobs? for you|new (?:vacanc|role|opportunit)",
    re.IGNORECASE,
)

_JOB_URL = re.compile(r"[?&]jk=([A-Za-z0-9]+)", re.IGNORECASE)
#: A SPONSORED listing links through `/pagead/clk?...&ad=<opaque>` and carries
#: no `jk` at all. Every card of the casual "title:(assembler OR ...)" alert
#: was one between 16 and 29 Nov 2026: 10 messages, each parsed to zero. The
#: `camk` parameter is the same for the same ad in every send (checked over
#: 8 messages and two ads), so it groups a card's anchors; it is never stored.
_SPONSORED = re.compile(r"/pagead/clk\b", re.IGNORECASE)
_CAMPAIGN = re.compile(r"[?&](?:amp;)?camk=([^&\s\"']+)", re.IGNORECASE)
#: "1 new engineering intern vacancy in All Sydney NSW" -- the only delimiter
#: the activation mail offers, since none of its links survive unwrapping.
_RESULT_HEADING = re.compile(
    r"^\d+\s+new\s+.*?\b(?:vacancy|vacancies|jobs?)\s+in\s+", re.IGNORECASE
)
#: Every listing ends with its posting age. Used to terminate a listing in the
#: activation mail, where there is no link to delimit one.
_POSTED_AGE = re.compile(
    r"^(?:just\s+posted|today|yesterday|active\s+\d+|employer\s+active|"
    r"\d+\+?\s*(?:minute|hour|day|week|month)s?\s+ago)\b",
    re.IGNORECASE,
)
#: Badges and calls to action, not listing fields.
_BADGE = re.compile(
    r"^(?:easily\s+apply|responsive\s+employer|hiring\s+multiple\s+candidates|"
    r"urgently\s+hiring|new|promoted|sponsored|apply\s+now|\u200b|\u200c)$",
    re.IGNORECASE,
)
#: Everything from here on is chrome. The last listing's block runs to the end
#: of the document, so without this the footer becomes its description.
_CHROME = re.compile(
    r"^(?:view\s+all\s+jobs|view\s+jobs|manage\s+(?:this\s+)?job\s+alert|"
    r"do\s+not\s+share|this\s+email\s+contains|salaries\s+estimated|"
    r"do\s+these\s+jobs\s+look\s+right|update\s+your\s+job\s+alert|"
    r"is\s+your\s+resume|create\s+your\s+indeed|find\s+jobs|sign\s+in|"
    r"these\s+jobs\s+match|posted\s+on|edit|unsubscribe|indeed\s+processes|"
    r"privacy\s+policy|terms|help|©|if\s+you\s+have\s+received)\b",
    re.IGNORECASE,
)
#: "Hatch   3.9     - Sydney NSW" -- the activation mail puts the employer,
#: its star rating and the location on one line.
_RATING = re.compile(r"\s*\b\d\.\d\b\s*")


def _job_id(href: str) -> str:
    found = _JOB_URL.search(href or "")
    return found.group(1) if found else ""


def _card_key(href: str) -> str:
    """What groups one card's anchors: its job id, or a sponsored ad's
    campaign key. Only a `jk` is ever an identity; see _listing."""
    job_id = _job_id(href)
    if job_id:
        return job_id
    if _SPONSORED.search(href or ""):
        found = _CAMPAIGN.search(href)
        return f"ad:{found.group(1)}" if found else f"ad:{href}"
    return ""


def _search_url(title: str, company: str) -> str:
    """Where a sponsored listing is sent: an Indeed search for it.

    The ad link itself is a per-recipient click tracker (`alid` is the
    alert's id, `tmtk` a send token) and carries no job id to rebuild a
    `viewjob` link from. A search for title and employer has neither, and
    lands on the job."""
    return "https://au.indeed.com/jobs?" + urlencode({"q": f"{title} {company}".strip()})


def _useful(lines: list[str]) -> list[str]:
    """Listing lines only: stop at the chrome, drop the badges."""
    out = []
    for line in lines:
        if _CHROME.match(line):
            break
        if _BADGE.match(line) or not line.strip("\u200b\u200c "):
            continue
        out.append(line)
    return out


def _company_and_location(lines: list[str]) -> tuple[str, str]:
    """(company, location) from the lines under the title.

    The two templates disagree: the daily alert puts them on separate lines,
    the activation mail combines them as "Hatch   3.9     - Sydney NSW". The
    star rating is Indeed's, not the employer's name.
    """
    if not lines:
        return "", ""
    first = lines[0]
    if " - " in first:
        company, _, location = first.partition(" - ")
        return _RATING.sub(" ", company).strip(), location.strip()
    company = _RATING.sub(" ", first).strip()
    location = lines[1] if len(lines) > 1 else ""
    return company, location


def _listing(title: str, lines: list[str], job_id: str, sent: date | None,
             sponsored: bool = False) -> ParsedListing:
    body = _useful(lines)
    if body and body[0] == title:
        body = body[1:]
    # Anything past the posting age is the next listing or the footer.
    for i, line in enumerate(body):
        if _POSTED_AGE.match(line):
            body = body[:i]
            break
    company, location = _company_and_location(body)
    return ParsedListing(
        native_id=job_id,
        title=title,
        company=company,
        location=location,
        # Rebuilt, not cleaned -- see the module docstring. Empty when the
        # template gave no id at all; dedupe.py fills it from the merged row.
        # A sponsored card has no id: identity falls back to the content
        # hash of employer and title, as for the activation mail, and the
        # link is a search for it.
        url=(f"https://au.indeed.com/viewjob?jk={job_id}" if job_id
             else _search_url(title, company) if sponsored else ""),
        snippet="\n".join([title, *body][:6]),
        # Indeed states none. Never inferred from "Posted on 11/8/2026".
        closing_date=None,
        posted_date=sent,
    )


def _from_links(body: str, sent: date | None) -> list[ParsedListing]:
    """The daily alert: one block per jk-bearing anchor."""
    blocks = mime.anchor_blocks(body, lambda href, _text: bool(_card_key(href)))

    order: list[str] = []
    best: dict[str, tuple[str, list[str]]] = {}
    for href, anchor_text, block in blocks:
        job_id = _card_key(href)
        lines = mime.text_lines(block)
        title, known = best.get(job_id, ("", []))
        if job_id not in best:
            order.append(job_id)
        # Consecutive links to the same job leave an EMPTY block between them,
        # and the logo's anchor has no text, so keep the richest of each.
        best[job_id] = (title or anchor_text, lines if len(lines) > len(known) else known)

    out = []
    for job_id in order:
        title, lines = best[job_id]
        title = title or (lines[0] if lines else "")
        if title:
            sponsored = job_id.startswith("ad:")
            out.append(_listing(title, lines, "" if sponsored else job_id, sent,
                                sponsored=sponsored))
    return out


def _from_heading(body: str, sent: date | None) -> list[ParsedListing]:
    """The activation mail: no usable links, so segment on the results heading."""
    lines = mime.text_lines(body)
    start = next((i for i, ln in enumerate(lines) if _RESULT_HEADING.match(ln)), None)
    if start is None:
        return []

    out: list[ParsedListing] = []
    current: list[str] = []
    for line in lines[start + 1:]:
        if _CHROME.match(line):
            break
        current.append(line)
        if _POSTED_AGE.match(line):
            useful = _useful(current)
            if useful:
                out.append(_listing(useful[0], useful, "", sent))
            current = []
    return out


def parse(msg: Message, today: date | None = None) -> list[Job]:
    today = today or date.today()
    if not is_job_alert(msg, senders=_ALERT_SENDERS, subject=_ALERT_SUBJECT):
        return []

    html, _plain = mime.bodies(msg)
    if not html:
        return []
    body = mime.drop_preheader(html)
    sent = mime.sent_date(msg)

    listings = _from_links(body, sent) or _from_heading(body, sent)

    jobs = []
    for listing in listings:
        if not listing.title:
            continue
        job = to_job(listing, SOURCE, today)
        if job is not None:
            jobs.append(job)
    return jobs
