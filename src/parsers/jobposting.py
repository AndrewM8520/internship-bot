"""Careers-page extraction. Pure functions, no I/O -- src/ingest/watchlist.py
does the fetching.

PLAN.md s6 says to hash each careers page and not parse it: "something changed
at Cochlear, go look" is enough, and writing ~19 bespoke page parsers is the
cost it warns against. That warning is about PER-EMPLOYER parsers, and it is
right. Nothing here is per-employer.

Instead there is a ladder, tried in order, and every rung is generic:

  1. `api`    -- the employer's careers page is a known ATS (Workday,
                 Greenhouse, Lever, SmartRecruiters), each of which has a
                 documented public JSON endpoint. One adapter per ATS FAMILY
                 covers every employer on that ATS, including ones added later.
  2. `jsonld` -- the page carries schema.org/JobPosting blocks. Google requires
                 these for a listing to appear in Google Jobs, so a surprising
                 number of career sites emit them.
  3. `hash`   -- neither worked. Fall back to exactly what s6 asked for.

Rungs 1 and 2 return the FULL job description, which no other source in this
project does. Adzuna returns a snippet and every alert email carries a teaser,
which is why 704 stored rows contain zero `open` eligibility verdicts -- the
year-level language is simply not in the payload. These are the first rows
where the classifier can see the whole ad, so they are the only rows that can
honestly earn `open`. That is the point of the phase, not a side effect.
"""

from __future__ import annotations

import html as html_module
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from hashlib import sha256
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from src.models import Job
from src.normalise import (
    NORM_VERSION,
    normalise_company,
    normalise_location,
    normalise_title,
)
from src.parsers.links import clean as clean_url

_SYDNEY = ZoneInfo("Australia/Sydney")

# -- ATS identification -------------------------------------------------------

WORKDAY = "workday"
GREENHOUSE = "greenhouse"
LEVER = "lever"
SMARTRECRUITERS = "smartrecruiters"

#: Recognised but with no public JSON API worth the maintenance. Detected so
#: the probe can SAY so -- "pageup, no api" is a useful answer, and much better
#: than a blank where the reader cannot tell detection from failure.
PAGEUP = "pageup"
TALEO = "taleo"
SUCCESSFACTORS = "successfactors"
IWORKFORNSW = "iworkfornsw"

#: Only these four have adapters below.
API_FAMILIES = (WORKDAY, GREENHOUSE, LEVER, SMARTRECRUITERS)

_HOST_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\.myworkdayjobs\.com$", WORKDAY),
    (r"(^|\.)(job-boards|boards)\.greenhouse\.io$", GREENHOUSE),
    (r"(^|\.)jobs\.lever\.co$", LEVER),
    (r"(^|\.)(jobs|careers)\.smartrecruiters\.com$", SMARTRECRUITERS),
    (r"\.pageuppeople\.com$", PAGEUP),
    (r"\.taleo\.net$", TALEO),
    (r"\.successfactors\.(com|eu)$", SUCCESSFACTORS),
    (r"(^|\.)iworkfor\.nsw\.gov\.au$", IWORKFORNSW),
)


def detect_ats(url: str) -> str | None:
    """Which applicant tracking system serves this URL, if any."""
    host = (urlparse(url or "").hostname or "").lower()
    if not host:
        return None
    for pattern, family in _HOST_PATTERNS:
        if re.search(pattern, host):
            return family
    return None


#: Below this, a JSON-LD `description` is a teaser rather than the ad. Not a
#: config knob on purpose: it guards `description_is_complete`, the one flag
#: standing between the eligibility classifier and inferring `open` from
#: silence, and a value set too low in config.yaml would quietly let a teaser
#: claim to be a full ad. config.yaml used to carry a `min_description_chars`
#: that nothing read, which is worse than either.
COMPLETE_DESCRIPTION_CHARS = 400


# -- hashing ------------------------------------------------------------------

_SCRIPT_STYLE = re.compile(
    r"<(script|style|noscript|svg)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

#: Tokens that change on every request without the page having changed. Left
#: in, they make the hash flap and the employer reports "changed" every single
#: run -- which is worse than not checking at all, because it trains the reader
#: to ignore the section.
_VOLATILE = (
    re.compile(r"\b[0-9a-f]{16,}\b", re.IGNORECASE),          # csrf/nonce/build ids
    re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE),
    re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2})?(\.\d+)?Z?"),  # timestamps
    re.compile(r"\b\d{10,13}\b"),                              # epoch seconds/millis
    re.compile(r"\b\d{1,2}:\d{2}\s*(am|pm)\b", re.IGNORECASE),  # clock times
)


def visible_text(html: str) -> str:
    """Markup stripped down to what a reader would see.

    Hashing the raw HTML looks more precise and is much worse: build tooling
    rewrites class names and injects nonces on every deploy, so the markup
    changes constantly while the listings do not. The visible text is the thing
    we actually care about having changed.
    """
    if not html:
        return ""
    text = _SCRIPT_STYLE.sub(" ", html)
    text = _COMMENT.sub(" ", text)
    text = _TAG.sub(" ", text)
    text = html_module.unescape(text)
    return _WS.sub(" ", text).strip()


def stable_text(html: str) -> str:
    """Visible text with the per-request noise removed. This is what we hash."""
    text = visible_text(html)
    for pattern in _VOLATILE:
        text = pattern.sub(" ", text)
    return _WS.sub(" ", text).strip()


def content_hash(html: str) -> str:
    return sha256(stable_text(html).encode("utf-8")).hexdigest()


# -- request plans ------------------------------------------------------------


@dataclass
class ApiPlan:
    """How to ask one ATS for its listings, and where the org/tenant came from."""

    family: str
    method: str
    url: str
    json_body: dict[str, Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    #: Identifiers the detail-fetch step needs to build per-job URLs.
    context: dict[str, str] = field(default_factory=dict)
    #: Whether the endpoint pages/searches rather than returning everything.
    #:
    #: Greenhouse and Lever hand back the entire board in one call, so the
    #: whole list is in hand and searching would only lose rows. Workday does
    #: not: it returns the newest 20 of however many thousand, unsorted by
    #: relevance. Boeing has 730 open roles worldwide and the default 20 came
    #: back as helicopter technicians in Germany -- correct, and useless. For
    #: those, ask for what we are actually looking for.
    searchable: bool = False


def search_bodies(plan: ApiPlan, terms: list[str]) -> list[tuple[str, dict[str, Any]]]:
    """(label, request body) per search term, for searchable endpoints.

    The label becomes part of the cache filename, so a replay can tell the
    "intern" results from the "graduate" ones.
    """
    if not plan.searchable or not terms:
        return [("all", dict(plan.json_body or {}))]
    out = []
    for term in terms:
        body = dict(plan.json_body or {})
        body["searchText"] = term
        out.append((re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-"), body))
    return out


def workday_country_facet(payload: Any, country: str = "Australia"
                          ) -> tuple[str, str, int] | None:
    """(facetParameter, id, count) for `country` in a Workday search response.

    Workday returns the newest 20 of however many roles match, worldwide, and
    the Australian ones are rarely among them: on 2026-09-19 Thales had 41
    Australian roles behind a 2,000-result "intern" search and ABB 3 behind
    1,069, and both employers had yielded nothing in five weeks -- HTTP 200,
    zero errors, zero listings. Even SMEC, which did yield, had 25 Australian
    results of 127 and was only ever shown the first 20 of the 127.

    The response carries its own filter vocabulary, so the id is READ here
    rather than hardcoded. It was the same id on all seven tenants measured,
    but nothing promises that. The country facet sits nested inside
    `locationMainGroup`, hence the walk. Returns None when the country is not
    among the facets, which means no role there matched this search.
    """
    def walk(facets, parent=None):
        for facet in facets or []:
            if not isinstance(facet, dict):
                continue
            param = facet.get("facetParameter") or parent
            for value in facet.get("values") or []:
                if not isinstance(value, dict):
                    continue
                if (value.get("descriptor") == country and value.get("id")
                        and param == "locationCountry"):
                    return param, str(value["id"]), int(value.get("count") or 0)
                if "values" in value:
                    found = walk([value], param)
                    if found:
                        return found
        return None

    if not isinstance(payload, dict):
        return None
    return walk(payload.get("facets"))


def with_facet(body: dict[str, Any], param: str, value_id: str,
               offset: int = 0) -> dict[str, Any]:
    """`body` restricted to one facet value, at `offset`."""
    out = dict(body)
    out["appliedFacets"] = {**(body.get("appliedFacets") or {}), param: [value_id]}
    out["offset"] = offset
    return out


_LOCALE = re.compile(r"^[a-z]{2}([-_][A-Za-z]{2,4})?$")


def _path_parts(url: str) -> list[str]:
    return [p for p in urlparse(url).path.split("/") if p]


def _workday_plan(url: str) -> ApiPlan | None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    tenant = host.split(".")[0]
    parts = _path_parts(url)
    # The locale segment is optional: both /en-US/Careers and /Careers occur.
    locale = parts[0] if parts and _LOCALE.match(parts[0]) else ""
    site = parts[1] if locale and len(parts) > 1 else (parts[0] if parts else "")
    if not tenant or not site:
        return None
    return ApiPlan(
        family=WORKDAY,
        method="POST",
        url=f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
        json_body={"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""},
        context={"host": host, "tenant": tenant, "site": site, "locale": locale},
        searchable=True,
    )


def _greenhouse_plan(url: str) -> ApiPlan | None:
    parts = _path_parts(url)
    org = parts[0] if parts else ""
    if not org:
        return None
    return ApiPlan(
        family=GREENHOUSE,
        method="GET",
        url=f"https://boards-api.greenhouse.io/v1/boards/{org}/jobs",
        params={"content": "true"},
        context={"org": org},
    )


def _lever_plan(url: str) -> ApiPlan | None:
    parts = _path_parts(url)
    org = parts[0] if parts else ""
    if not org:
        return None
    return ApiPlan(
        family=LEVER,
        method="GET",
        url=f"https://api.lever.co/v0/postings/{org}",
        params={"mode": "json"},
        context={"org": org},
    )


def _smartrecruiters_plan(url: str) -> ApiPlan | None:
    parts = _path_parts(url)
    org = parts[0] if parts else ""
    if not org:
        return None
    return ApiPlan(
        family=SMARTRECRUITERS,
        method="GET",
        url=f"https://api.smartrecruiters.com/v1/companies/{org}/postings",
        params={"limit": 100},
        context={"org": org},
    )


_PLANNERS = {
    WORKDAY: _workday_plan,
    GREENHOUSE: _greenhouse_plan,
    LEVER: _lever_plan,
    SMARTRECRUITERS: _smartrecruiters_plan,
}


def api_plan(url: str) -> ApiPlan | None:
    """The list-endpoint request for `url`, or None if its ATS has no adapter."""
    family = detect_ats(url)
    planner = _PLANNERS.get(family or "")
    return planner(url) if planner else None


def detail_url(plan: ApiPlan, job_ref: str) -> str | None:
    """Where the FULL description for one listing lives, if a second call is
    needed. Greenhouse and Lever return it in the list response; Workday and
    SmartRecruiters do not.
    """
    if not job_ref:
        return None
    if plan.family == WORKDAY:
        host = plan.context.get("host", "")
        tenant = plan.context.get("tenant", "")
        site = plan.context.get("site", "")
        return f"https://{host}/wday/cxs/{tenant}/{site}{job_ref}"
    if plan.family == SMARTRECRUITERS:
        org = plan.context.get("org", "")
        return f"https://api.smartrecruiters.com/v1/companies/{org}/postings/{job_ref}"
    return None


# -- shared helpers -----------------------------------------------------------


def _text(value: Any) -> str:
    """Any ATS field -> clean plain text. Several return escaped HTML."""
    if value is None:
        return ""
    return visible_text(str(value))


def _parse_date(value: Any) -> date | None:
    if not value or not isinstance(value, str):
        return None
    raw = value.strip()
    for candidate in (raw, raw.replace("Z", "+00:00")):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        # Every date in this system is Sydney-local. An ATS deadline arrives
        # in UTC or the employer's own offset, and truncating it THERE puts
        # "2026-09-30T14:00:00Z" on the 30th when in Sydney it is already the
        # 1st -- a day out on exactly the field the urgent alert runs on.
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(_SYDNEY)
        return parsed.date()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            pass
    return None


def _build(
    *,
    native_id: str,
    title: str,
    company: str,
    location: str,
    url: str,
    description: str,
    description_is_complete: bool,
    posted: date | None,
    closing: date | None,
    today: date,
    slug: str,
) -> Job | None:
    title = _WS.sub(" ", (title or "").strip())
    if not title or not native_id:
        return None
    city, state, bucket = normalise_location(location or "")
    return Job(
        source_ids=f"watchlist:{slug}:{native_id}",
        title=title,
        company=company,
        location=location or "",
        url=clean_url(url or ""),
        source="watchlist",
        all_sources="watchlist",
        description=description or "",
        company_norm=normalise_company(company),
        title_norm=normalise_title(title),
        location_city=city,
        location_state=state,
        location_bucket=bucket,
        norm_version=NORM_VERSION,
        # The whole reason this phase can produce an `open` verdict at all.
        # Never claim it for a description we did not actually retrieve.
        description_is_complete=bool(description_is_complete and description.strip()),
        salary_min=None,
        salary_max=None,
        salary_is_estimated=False,
        posted_date=posted,
        closing_date=closing,
        first_seen=today,
        last_seen=today,
    )


# -- per-family list parsing --------------------------------------------------


def _parse_workday(payload, employer, plan, today, slug):
    jobs, refs = [], {}
    host = plan.context.get("host", "")
    locale = plan.context.get("locale", "")
    site = plan.context.get("site", "")
    for row in payload.get("jobPostings") or []:
        path = str(row.get("externalPath") or "")
        bullets = [str(b) for b in (row.get("bulletFields") or []) if b]
        native_id = bullets[0] if bullets else path.rsplit("/", 1)[-1]
        prefix = f"/{locale}" if locale else ""
        job = _build(
            native_id=native_id,
            title=_text(row.get("title")),
            company=employer,
            location=_text(row.get("locationsText")),
            url=f"https://{host}{prefix}/{site}{path}" if path else "",
            # The list response carries no description at all -- only a
            # "posted 3 days ago" bullet. Claiming completeness here would let
            # the classifier read `open` out of a field that was never sent.
            description="",
            description_is_complete=False,
            posted=None,
            closing=None,
            today=today,
            slug=slug,
        )
        if job:
            jobs.append(job)
            refs[job.source_ids] = path
    return jobs, refs


def _parse_greenhouse(payload, employer, plan, today, slug):
    jobs = []
    for row in payload.get("jobs") or []:
        content = html_module.unescape(str(row.get("content") or ""))
        job = _build(
            native_id=str(row.get("id") or ""),
            title=_text(row.get("title")),
            company=employer,
            location=_text((row.get("location") or {}).get("name")),
            url=str(row.get("absolute_url") or ""),
            description=visible_text(content),
            description_is_complete=True,
            posted=_parse_date(row.get("first_published") or row.get("updated_at")),
            closing=None,
            today=today,
            slug=slug,
        )
        if job:
            jobs.append(job)
    return jobs, {}


def _parse_lever(payload, employer, plan, today, slug):
    jobs = []
    rows = payload if isinstance(payload, list) else (payload.get("postings") or [])
    for row in rows:
        categories = row.get("categories") or {}
        posted = row.get("createdAt")
        job = _build(
            native_id=str(row.get("id") or ""),
            title=_text(row.get("text")),
            company=employer,
            location=_text(categories.get("location")),
            url=str(row.get("hostedUrl") or ""),
            description=_text(row.get("descriptionPlain") or row.get("description")),
            description_is_complete=True,
            # Epoch millis. Read in Sydney time like every other date here,
            # not in whatever zone the host happens to be set to.
            posted=(
                datetime.fromtimestamp(posted / 1000, _SYDNEY).date()
                if isinstance(posted, (int, float)) else _parse_date(posted)
            ),
            closing=None,
            today=today,
            slug=slug,
        )
        if job:
            jobs.append(job)
    return jobs, {}


def _parse_smartrecruiters(payload, employer, plan, today, slug):
    jobs, refs = [], {}
    org = plan.context.get("org", "")
    for row in payload.get("content") or []:
        native_id = str(row.get("id") or "")
        loc = row.get("location") or {}
        where = ", ".join(
            str(loc.get(k)) for k in ("city", "region", "country") if loc.get(k)
        )
        job = _build(
            native_id=native_id,
            title=_text(row.get("name")),
            company=employer,
            location=where,
            url=f"https://jobs.smartrecruiters.com/{org}/{native_id}",
            description="",              # the detail call supplies it
            description_is_complete=False,
            posted=_parse_date(row.get("releasedDate")),
            closing=None,
            today=today,
            slug=slug,
        )
        if job:
            jobs.append(job)
            refs[job.source_ids] = native_id
    return jobs, refs


_LIST_PARSERS = {
    WORKDAY: _parse_workday,
    GREENHOUSE: _parse_greenhouse,
    LEVER: _parse_lever,
    SMARTRECRUITERS: _parse_smartrecruiters,
}


def parse_listing_payload(
    plan: ApiPlan, payload: Any, employer: str, today: date, slug: str
) -> tuple[list[Job], dict[str, str]]:
    """An ATS list response -> Jobs, plus {source_ids: detail-ref} for the
    families whose descriptions need a second call.
    """
    parser = _LIST_PARSERS.get(plan.family)
    if parser is None or payload is None:
        return [], {}
    if plan.family != LEVER and not isinstance(payload, dict):
        return [], {}
    return parser(payload, employer, plan, today, slug)


# -- detail payloads ----------------------------------------------------------


def apply_detail(family: str, job: Job, payload: Any) -> Job:
    """Merge a per-job detail response into an already-built Job, in place.

    Only this step may set description_is_complete=True for Workday and
    SmartRecruiters, because only here has the description actually arrived.
    """
    if not isinstance(payload, dict):
        return job

    if family == WORKDAY:
        info = payload.get("jobPostingInfo") or {}
        description = visible_text(str(info.get("jobDescription") or ""))
        if description:
            job.description = description
            job.description_is_complete = True
        job.closing_date = _parse_date(info.get("endDate")) or job.closing_date
        job.posted_date = _parse_date(info.get("startDate")) or job.posted_date
        external = str(info.get("externalUrl") or "")
        if external:
            job.url = clean_url(external)

    elif family == SMARTRECRUITERS:
        ad = payload.get("jobAd") or payload.get("defaultJobAd") or {}
        sections = ad.get("sections") or {}
        parts = [
            _text((sections.get(key) or {}).get("text"))
            for key in ("companyDescription", "jobDescription", "qualifications",
                        "additionalInformation")
        ]
        description = " ".join(p for p in parts if p).strip()
        if description:
            job.description = description
            job.description_is_complete = True
        job.closing_date = _parse_date(payload.get("expiresOn")) or job.closing_date
        # The posting's own canonical URL beats the one built from the org
        # slug, which is only a guess at the public path.
        canonical = str(payload.get("postingUrl") or payload.get("applyUrl") or "")
        if canonical:
            job.url = clean_url(canonical)

    return job


# -- JSON-LD ------------------------------------------------------------------

_LD_BLOCK = re.compile(
    r'<script[^>]+type\s*=\s*["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)


def _walk_ld(node: Any, out: list[dict]) -> None:
    """JobPosting objects hide at every depth: bare, in a list, or under
    @graph. Walk rather than assume a shape.
    """
    if isinstance(node, list):
        for item in node:
            _walk_ld(item, out)
    elif isinstance(node, dict):
        types = node.get("@type")
        types = types if isinstance(types, list) else [types]
        if any(str(t).lower() == "jobposting" for t in types if t):
            out.append(node)
        for key in ("@graph", "itemListElement", "item", "mainEntity"):
            if key in node:
                _walk_ld(node[key], out)


def jsonld_postings(html: str) -> list[dict]:
    """Every schema.org/JobPosting object embedded in the page."""
    found: list[dict] = []
    for block in _LD_BLOCK.findall(html or ""):
        try:
            payload = json.loads(block.strip())
        except (ValueError, TypeError):
            continue        # one malformed block must not cost the others
        _walk_ld(payload, found)
    return found


def _ld_location(posting: dict) -> str:
    loc = posting.get("jobLocation")
    loc = loc[0] if isinstance(loc, list) and loc else loc
    if not isinstance(loc, dict):
        return _text(loc)
    address = loc.get("address")
    if isinstance(address, dict):
        return ", ".join(
            str(address[k]) for k in
            ("addressLocality", "addressRegion", "addressCountry")
            if address.get(k) and isinstance(address[k], str)
        )
    return _text(address or loc.get("name"))


def _ld_company(posting: dict, fallback: str) -> str:
    org = posting.get("hiringOrganization")
    if isinstance(org, dict):
        return _text(org.get("name")) or fallback
    return _text(org) or fallback


def parse_jsonld(
    html: str, employer: str, page_url: str, today: date, slug: str
) -> list[Job]:
    jobs: list[Job] = []
    for posting in jsonld_postings(html):
        native = (
            posting.get("identifier", {}).get("value")
            if isinstance(posting.get("identifier"), dict)
            else posting.get("identifier")
        )
        title = _text(posting.get("title"))
        url = str(posting.get("url") or posting.get("sameAs") or page_url or "")
        native_id = str(native or "").strip() or url or title
        description = _text(posting.get("description"))
        job = _build(
            native_id=native_id,
            title=title,
            company=_ld_company(posting, employer),
            location=_ld_location(posting),
            url=url,
            description=description,
            # JSON-LD's `description` is the full ad -- Google rejects the
            # markup otherwise -- but some sites emit a one-line teaser anyway.
            # Anything that short cannot be a complete ad, and letting it claim
            # otherwise is how the classifier would start inferring `open` from
            # silence again.
            description_is_complete=len(description) >= COMPLETE_DESCRIPTION_CHARS,
            posted=_parse_date(posting.get("datePosted")),
            closing=_parse_date(posting.get("validThrough")),
            today=today,
            slug=slug,
        )
        if job:
            jobs.append(job)
    return jobs
