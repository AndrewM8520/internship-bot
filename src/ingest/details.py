"""The full text of a LinkedIn listing, for the few worth reading.

DECIDED 2026-11-17, my call ("im happy with including linkedin ... if it
could work"). Why it exists, measured on the mail to 2026-11-13:

  * 17 of my 41 marks were `not yet` -- wrong year group -- and the
    classifier could not have known. Every alert email carries a snippet:
    LinkedIn's average 130 characters, and across 4,288 stored rows the
    eligibility classifier returned a verdict other than `unknown` for 272.
  * Nothing but the watchlist ever set `description_is_complete`: 3 of 660
    surfaced rows.

Which sites will serve a listing to a script was probed that day, one request
each, with the bot's own User-Agent:

    LinkedIn (guest page)   200, ~5,000 characters of description
    Prosple                 403
    Indeed                  401
    Adzuna                  403
    Glassdoor               403
    Macquarie CareerHub     redirects to the university login
    Seek, GradConnection    not tried: the stored links are per-recipient
                            tracking links, and following one is a click

So this is LinkedIn only, and it is LinkedIn's unauthenticated page -- the
one a search engine or a logged-out browser gets. No account is involved.

What it costs, said plainly. `docs/plan.md` s3 made the watchlist the only thing
allowed to fetch a page, and the watchlist honours robots.txt; LinkedIn's
robots.txt and terms forbid automated reading, so this departs from both.
The exposure is the NAS's address being throttled, which is why the pass is
small and gives up early: listings that already pass the gates only, a cap
per run, a pause between requests, and the first refusal ends it until the
next run. Turn it off in config.yaml (`details.linkedin.enabled`) and the
pipeline is exactly what it was.

Each page is cached before it is parsed, one file per listing, and a cached
page is never fetched twice -- so a replay re-reads them for free.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

import requests

from src.config import DETAILS_DIR, Config
from src.ingest.watchlist import USER_AGENT
from src.models import SURFACED_VERDICTS, Job
from src.normalise import OFFSHORE
from src.relevance import SURFACED_RELEVANCE
from src.rolelevel import SURFACED_LEVELS
from src.surfacing import is_answered, listed_on

SOURCE = "linkedin"
GUEST_URL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{id}"

_VIEW_URL = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d+)", re.IGNORECASE)
_SOURCE_ID = re.compile(r"(?:^|,)\s*linkedin:(\d+)")

#: The element holding the advertiser's own text, and nothing of LinkedIn's.
_DESCRIPTION_CLASS = "show-more-less-html__markup"

#: Shorter than this and it is not a description, it is a layout change.
MIN_DESCRIPTION = 200

#: Statuses that mean "stop asking": a rate limit, or LinkedIn's own 999.
_REFUSED = frozenset({401, 403, 429, 999})
_GONE = frozenset({404, 410})

#: A board's own note in a stored description ("Casual and part-time listing
#: from ..."), which src/rolelevel.py trusts. A row carrying one came from
#: another source as well; replacing its text would throw the note away.
_BOARD_NOTE = re.compile(
    r"\b(?:casual|part[- ]time|full[- ]time|open to international students) listing\b",
    re.IGNORECASE,
)

META_GONE = "details.linkedin.gone"


@dataclass
class DetailStats:
    candidates: int = 0
    read: int = 0            # descriptions replaced, from the network or the cache
    requested: int = 0       # HTTP requests made, whatever came back
    fetched: int = 0         # HTTP requests that returned a page
    fetched_read: int = 0    # ...and had a description in them
    from_cache: int = 0
    gone: int = 0            # 404: the listing has been taken down
    unparsed: int = 0        # a page came back and no description was in it
    failed: int = 0
    over_budget: int = 0     # left for a later run
    refused: str = ""        # why the pass stopped early, if it did
    replay: bool = False
    #: The rows whose text was replaced, for the caller to classify again.
    changed: list[Job] = field(default_factory=list)


class _Description(HTMLParser):
    """The text of the description element, with block tags as line breaks."""

    _BLOCK = {"p", "br", "li", "ul", "ol", "div", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0          # > 0 while inside the description element
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if self.depth:
            if tag not in ("br", "img", "hr"):
                self.depth += 1
            if tag in self._BLOCK:
                self.parts.append("\n")
        elif _DESCRIPTION_CLASS in (dict(attrs).get("class") or "").split():
            self.depth = 1

    def handle_endtag(self, tag):
        if self.depth and tag not in ("br", "img", "hr"):
            self.depth -= 1
            if tag in self._BLOCK:
                self.parts.append("\n")

    def handle_data(self, data):
        if self.depth:
            self.parts.append(data)


def parse(page: str) -> str:
    """The advertiser's description from a guest job page, or ""."""
    parser = _Description()
    parser.feed(page or "")
    text = "".join(parser.parts)
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def linkedin_id(job: Job) -> str | None:
    for pattern, text in ((_VIEW_URL, job.url), (_SOURCE_ID, job.source_ids)):
        match = pattern.search(text or "")
        if match:
            return match.group(1)
    return None


def wanted(job: Job, today: date) -> bool:
    """Worth one request: it would be shown, and its text is a snippet.

    The three classifier gates, asked directly rather than through
    surfacing.is_surfaced: an interstate role is filed there unless it says
    it pays for the move, and the full text is the only place it could.
    """
    return (
        linkedin_id(job) is not None
        and not job.description_is_complete
        and job.eligibility_verdict in SURFACED_VERDICTS
        and job.role_level in SURFACED_LEVELS
        and job.relevance in SURFACED_RELEVANCE
        and job.location_bucket != OFFSHORE
        and not is_answered(job, today)
        and not _BOARD_NOTE.search(job.description or "")
    )


def cache_path(listing_id: str) -> Path:
    return DETAILS_DIR / SOURCE / f"{listing_id}.html"


def _gone(store) -> dict[str, str]:
    try:
        return json.loads(store.get_meta(META_GONE) or "{}")
    except ValueError:
        return {}


def enrich(
    jobs: list[Job],
    config: Config,
    store,
    *,
    replay: bool = False,
    session: requests.Session | None = None,
    today: date | None = None,
    sleep=time.sleep,
) -> DetailStats:
    """Replace the snippet on each wanted row with the listing's full text.

    Mutates the jobs it reads and returns them in `stats.changed`; the caller
    classifies those again. Never raises for a network fault: a listing it
    could not read keeps its snippet and is tried on a later run.
    """
    today = today or date.today()
    stats = DetailStats(replay=replay)
    if not config.get("details.linkedin.enabled", False):
        return stats

    budget = int(config.get("details.linkedin.max_per_run", 8))
    delay = float(config.get("details.linkedin.delay_seconds", 6.0))
    timeout = int(config.get("details.linkedin.timeout_seconds", 20))
    max_failures = int(config.get("details.linkedin.max_failures", 3))

    # Newest first: when the budget runs out, what waits is the older half.
    candidates = sorted(
        (j for j in jobs if wanted(j, today)),
        key=lambda j: (listed_on(j) or date.min, j.id), reverse=True,
    )
    stats.candidates = len(candidates)
    gone = _gone(store)
    sess = session
    requested = 0
    from_network = False

    for job in candidates:
        listing_id = linkedin_id(job)
        path = cache_path(listing_id)
        if path.exists():
            page = path.read_text(encoding="utf-8", errors="replace")
            stats.from_cache += 1
            from_network = False
        elif replay or listing_id in gone or stats.refused:
            continue
        elif requested >= budget:
            stats.over_budget += 1
            continue
        else:
            if requested and delay:
                sleep(delay)
            requested += 1
            stats.requested = requested
            sess = sess or requests.Session()
            try:
                response = sess.get(
                    GUEST_URL.format(id=listing_id), timeout=timeout,
                    headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
                )
            except requests.RequestException as exc:
                stats.failed += 1
                if stats.failed >= max_failures:
                    stats.refused = f"{stats.failed} requests failed ({type(exc).__name__})"
                continue
            if response.status_code in _GONE:
                gone[listing_id] = today.isoformat()
                stats.gone += 1
                continue
            if response.status_code in _REFUSED:
                stats.refused = f"LinkedIn answered {response.status_code}"
                continue
            if response.status_code != 200:
                stats.failed += 1
                if stats.failed >= max_failures:
                    stats.refused = f"{stats.failed} requests failed (HTTP {response.status_code})"
                continue
            page = response.text
            # Cached BEFORE it is parsed, like every other fetch here.
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(page, encoding="utf-8")
            stats.fetched += 1
            from_network = True

        text = parse(page)
        if len(text) < MIN_DESCRIPTION:
            stats.unparsed += 1
            continue
        job.description = text
        # Honest: this is the whole of what the advertiser wrote, retrieved.
        job.description_is_complete = True
        stats.read += 1
        stats.fetched_read += from_network
        stats.changed.append(job)

    if stats.gone:
        store.set_meta(META_GONE, json.dumps(gone, sort_keys=True))
    return stats
