"""Macquarie "MQ Student Employment | Jobs of the Week" -- forwarded.

The one source docs/plan.md s5 ranked above every aggregator, because uni-exclusive
listings never reach one and are open to all year levels far more often than
external programs. It reaches the bot only by FORWARD: the newsletter goes to
my university address, which the bot cannot read (docs/design-notes.md
"Macquarie"), so an Outlook rule sends a copy to the bot's Gmail. Everything below
is written against two real forwarded copies (2026-09-25), and the fixture is
the forwarded form -- Outlook's "From: / Sent: / To:" preamble and all --
because that is the only form this parser will ever see.

The layout is the most regular in the project. Each section is a heading
followed by one bullet per listing:

    <h3>Featured Internships</h3>
    <ul><li><a href="...careerhub.mq.edu.au/students/jobs/6023204">Title</a>
            | Employer | Suburb | Closes 23 Oct</li> ...

"Featured Jobs" additionally splits into <b>Casual and Part-time</b> and
<b>Full-time</b>. Location is sometimes absent; the "Closes" is always last.

The newsletter was re-laid-out over three editions (22 Oct - 5 Nov 2026) and
the parser follows it: "Featured Jobs" became "New jobs this week" and then
"Latest Jobs and Opportunities"; the graduate and internship sections merged
into "Early career"; volunteering got its own "Volunteer" section; and the
"Jobs open to International Students" section was replaced by an asterisk
after the closing date ("Closes 25 Nov*"). The asterisk is deliberately NOT
turned back into the "open to international students listing" line: that
line is trusted by src/rolelevel.py because the old SECTION was the board's
part-time student work, and the asterisk also sits on Full-time listings.
The tracker wrapper (`et.careerhub.com.au/Link/v1/<guid>/<token>?url=...`)
carries a per-recipient token, and links.unwrap() follows the `url=` to the
real CareerHub page, whose numeric id is the native id.

The SECTION is listing data here, and it is kept: it is the board's own
statement of the arrangement. "Production Operators" says nothing about
casual work in its title; the section it sits under does. It goes into the
description as "<section> listing from MQ Student Employment", which is where
src/rolelevel.py's description rescue can see it. I asked (2026-09-25) for
exactly that: the internships section through the usual gates, and the
casual/part-time section for engineering-adjacent work that pays.

The gate is structural, like prosple.py: a message is an edition if it links
to `/students/jobs/<id>` pages. Events, workshops and the "Tips" chrome link
elsewhere and never parse. The "Weekly Spotlight" and "Other Opportunities"
sections have no job links and produce nothing.
"""

from __future__ import annotations

import re
from datetime import date
from email.message import Message

from src.models import Job
from src.parsers import mime
from src.parsers.base import ParsedListing, parse_closing_date, to_job
from src.parsers.links import unwrap

SOURCE = "macquarie"

_JOB_PATH = re.compile(r"careerhub\.mq\.edu\.au/students/jobs/(\d+)", re.IGNORECASE)

#: Section headings, in the order the newsletter uses them. Matched by
#: prefix so a stray "&amp;" or trailing "!" does not lose a section.
_HEADING = re.compile(r"<(h[1-6]|b|strong)\b[^>]*>(.*?)</\1>", re.IGNORECASE | re.DOTALL)
_KNOWN_SECTIONS = (
    "casual and part-time", "full-time", "jobs open to international students",
    "featured graduate programs", "featured internships", "featured jobs",
    # 5 Nov 2026: internships and graduate programs under one heading.
    "early career",
    # Named so they can be skipped: see _SKIPPED_SECTIONS.
    "responsible volunteering", "volunteer opportunities",
)
#: Headings that must be the WHOLE heading. Headings are found as bold text,
#: and a bold "Volunteer at Lifeline Book Fair" is a title, not a section.
_EXACT_SECTIONS = ("volunteer",)
#: Headings that are chrome, not a section a listing belongs to.
_IGNORED_HEADINGS = ("from:", "sent:", "to:", "subject:")

#: Sections whose listings are not jobs. "Responsible volunteering" first
#: appeared in the 15 Oct edition: unpaid placements, mostly abroad ("Human
#: Rights Advocacy Internship -- Art in Tanzania, Africa"). I asked for paid
#: work and real internships, and an "Internship" title would pass the role
#: gate, so these are declined at the door -- source scoping, as offshore
#: watchlist listings are, not deletion.
#: From 5 Nov the heading is plain "Volunteer" (a Lifeline book fair, a
#: gardening program), and both of its listings were being stored as jobs.
_SKIPPED_SECTIONS = ("responsible volunteering", "volunteer")

#: "Closed 14 Nov" is an editor's typo for "Closes" (15 Oct edition); read
#: as anything else it became the listing's LOCATION. "Close 26 Nov*" is the
#: same typo the other way (22 and 29 Oct, four listings), and those were
#: stored with no deadline at all. A date has to follow, so an employer
#: called "Close the Loop" is still an employer.
_CLOSES = re.compile(r"^clos(?:e|es|ed|ing)\b\s*(.*\d.*)$", re.IGNORECASE)


def _job_id(href: str) -> str:
    found = _JOB_PATH.search(unwrap(href))
    return found.group(1) if found else ""


def _section_at(headings: list[tuple[int, str]], position: int) -> str:
    """The nearest known heading above `position`. "" before the first."""
    current = ""
    for start, name in headings:
        if start > position:
            break
        current = name
    return current


def _headings(html: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for match in _HEADING.finditer(html):
        text = mime.strip_html(match.group(2)).strip().lower()
        if not text or text.startswith(_IGNORED_HEADINGS):
            continue
        if text in _EXACT_SECTIONS:
            out.append((match.start(), text))
            continue
        for known in _KNOWN_SECTIONS:
            if text.startswith(known):
                out.append((match.start(), known))
                break
        else:
            # An unknown heading still ENDS the previous section: "Other
            # Opportunities, Events, & Workshops" has no job links, but if it
            # ever did they must not be filed as internships. It ends it with
            # NO name: the section is written into the description, which is
            # classifier input, and a spotlight heading such as "Internship
            # in Jakarta" would make every job link under it a student role.
            out.append((match.start(), ""))
    return out


#: Anchors that link a job but are not its title. Two real cases: a
#: "Weekly Spotlight" blurb with an "Apply now" button, and one bullet where
#: the editor pasted a second "Apply Now" link mid-line, pointing at a
#: DIFFERENT job id. Neither is a listing with a name.
_NOT_A_TITLE = re.compile(r"^\W*apply\s+now\W*$", re.IGNORECASE)
_LI_END = re.compile(r"</li\s*>", re.IGNORECASE)
_WS = re.compile(r"\s+")


def _item_text(block_html: str) -> str:
    """The bullet's own text, one line, from the anchor to its </li>.

    Outlook's forward re-wraps the HTML, so the anchor text itself carries a
    newline after its first word ("Paralegal\n/ Legal Secretary") -- reading
    the first LINE gave a title of "Paralegal" and a company of "Paralegal".
    Whitespace is collapsed over the whole bullet instead.
    """
    end = _LI_END.search(block_html)
    fragment = block_html[:end.start()] if end else block_html
    return _WS.sub(" ", mime.strip_html(fragment)).strip()


def _fields(item: str) -> tuple[str, str, str, str]:
    """(title, company, location, closing text) from
    'Title | Employer | Suburb | Closes 23 Oct'.

    Fields are matched by SHAPE, not position: the location is optional, and
    "Closes" is recognised by its word. Three cells is employer + closing;
    four is employer + location + closing. The title is the whole first cell,
    not just the anchor text: "Casual Maths Tutor - No experience needed
    (Casual)" has its "(Casual)" outside the link.
    """
    cells = [c.strip() for c in item.split("|")]
    title = _undouble(cells[0]) if cells else ""
    company = location = closing = ""
    rest: list[str] = []
    for cell in cells[1:]:
        if not cell or _NOT_A_TITLE.match(cell):
            continue
        found = _CLOSES.match(cell)
        if found:
            closing = found.group(1)
            break
        rest.append(cell)
    if rest:
        company = rest[0]
    if len(rest) > 1:
        location = rest[1]
    return title, company, location, closing


def _undouble(title: str) -> str:
    """'Casual Holiday Care EducatorsCasual Holiday Care Educators' -- the
    editor pasted the title twice into one bullet. Real data, once."""
    half = len(title) // 2
    if len(title) >= 8 and title[:half] == title[half:]:
        return title[:half]
    return title


def parse(msg: Message, today: date | None = None) -> list[Job]:
    today = today or date.today()
    html, _plain = mime.bodies(msg)
    if not html:
        return []
    sent = mime.sent_date(msg)
    headings = _headings(html)

    # Every job link is its own anchor, and the `<li>` text after it is the
    # listing; the block runs to the next job link, which is far enough.
    blocks = mime.anchor_blocks(
        html, lambda href, text: bool(_job_id(href)) and not _NOT_A_TITLE.match(text or "")
    )
    # anchor_blocks gives no offsets, but each block is a verbatim slice of
    # the html starting at its anchor, in document order -- so its position
    # (and hence its heading) is where it next occurs.
    cursor = 0
    jobs: list[Job] = []
    seen: set[str] = set()
    for href, _anchor_text, block in blocks:
        position = html.find(block, cursor)
        if position < 0:
            position = cursor
        cursor = position + 1
        section = _section_at(headings, position)
        if section.startswith(_SKIPPED_SECTIONS):
            continue

        job_id = _job_id(href)
        if job_id in seen:
            continue
        seen.add(job_id)

        title, company, location, closing = _fields(_item_text(block))
        if not title:
            continue
        pretty = section.replace("featured ", "").capitalize() if section else ""
        description = (
            f"{pretty} listing from MQ Student Employment" if pretty
            else "Listing from MQ Student Employment"
        )
        listing = ParsedListing(
            native_id=job_id,
            title=title,
            company=company,
            location=location,
            url=unwrap(href),
            snippet=description,
            # Against the day the edition was SENT. "Closes 27 Nov" is
            # year-less; read against a later day it rolls forward a year,
            # which is how a December backlog read of a 20 Nov edition
            # stored 27 Nov 2027.
            closing_date=parse_closing_date(closing, sent or today) if closing else None,
            posted_date=sent,
        )
        job = to_job(listing, SOURCE, today)
        if job is not None:
            jobs.append(job)
    return jobs
