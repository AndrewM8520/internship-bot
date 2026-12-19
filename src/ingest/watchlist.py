"""Employer careers-page checker (docs/plan.md s6, Phase 9).

docs/plan.md s3 makes this the ONE component allowed to fetch a web page: everything
else in the project is an aggregator over email and one real API. That licence
is narrow and this module keeps it narrow -- robots.txt is honoured, the
User-Agent identifies the bot, there is a delay between employers, and the
whole pass is capped by a wall-clock budget. Four runs a week against twenty
public careers pages is the entire footprint.

Two things come out of a check, and they are independent:

  * a CHANGE FLAG, from a hash of the page's stable visible text. This is what
    s6 actually asked for -- "something changed at Cochlear, go look" -- and it
    works even for a site nothing can parse.
  * LISTINGS, when the employer sits on a known ATS or emits JSON-LD. See
    src/parsers/jobposting.py for why this does not amount to the ~19 bespoke
    parsers s6 warns against.

An employer can produce either, both, or neither. Neither is a normal outcome
for a JavaScript-only careers page, not an error, and it still leaves the hash
doing useful work.

Every response is written to data/watchlist/<utc-timestamp>/ BEFORE it is
parsed, exactly as src/ingest/adzuna.py caches Adzuna JSON and tools/
capture_mail.py caches .eml. That is what makes --replay-watchlist free: the
extraction ladder can be iterated over real payloads without going near the
network, and without any employer noticing.
"""

from __future__ import annotations

import json
import time
import urllib.robotparser
from dataclasses import dataclass, field
from hashlib import sha256
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import requests

from src.config import WATCHLIST_DIR, Config
from src.ingest import new_run_id, newest_run, run_date
from src.models import Job
from src.normalise import names_another_country as _names_another_country
from src.parsers import jobposting
from src.rolelevel import SURFACED_LEVELS, RoleLevelClassifier
from src.watchlist import Employer, employers as all_employers, fetchable

SOURCE = "watchlist"

#: Identifies the bot and points at a human. docs/plan.md s3's whole argument for
#: being an aggregator is that we are not pretending to be a browser.
USER_AGENT = (
    "internship-bot/1.0 (personal job-alert aggregator; "
    "checks ~20 careers pages 4x/week)"
)


@dataclass
class EmployerStats:
    name: str = ""
    slug: str = ""
    tier: str = ""
    url: str = ""
    mode: str = ""              # the mode actually used, after `auto` resolved
    ats: str = ""
    changed: bool = False
    first_seen: bool = False    # no prior hash: not a change, just a baseline
    listings: int = 0
    #: Of those listings, how many arrived with a COMPLETE description. The
    #: number this whole phase is measured on -- see print_watchlist_summary.
    described: int = 0
    dropped_offshore: int = 0
    #: The ATS answered and its payload parsed, whatever survived filtering.
    #: Distinguishes "Boeing has no Australian student roles this week" from
    #: "Boeing did not answer", which look identical in the listings column
    #: and mean opposite things.
    api_responded: bool = False
    #: The ATS endpoint answered 200 with something that was not JSON -- an
    #: outage or maintenance page. Not "no listings", and not a page change.
    api_garbled: bool = False
    #: source_ids the ATS's own country filter returned. Carried here because
    #: the Australia filter runs twice (before the detail budget is spent, and
    #: again over whatever the ladder produced) and both passes must agree.
    confirmed_local: set = field(default_factory=set)
    details_fetched: int = 0
    http_status: int | None = None
    calls: int = 0
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


@dataclass
class WatchlistStats:
    per_employer: dict[str, EmployerStats] = field(default_factory=dict)
    run_id: str | None = None
    replayed_from: str | None = None
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    hit_time_budget: bool = False
    #: Employers whose `consecutive_errors` has been climbing across runs,
    #: as "cochlear (3 runs, last ok 2026-08-01)". Written by fetch() from
    #: watchlist_state, because the count spans runs and one run cannot see
    #: it. Nothing read `consecutive_errors` before this: it was recorded
    #: faithfully and surfaced nowhere, which is a rot detector no one is
    #: told about.
    rotting: list[str] = field(default_factory=list)

    @property
    def replayed(self) -> bool:
        return self.replayed_from is not None

    @property
    def checked(self) -> int:
        return len(self.per_employer)

    @property
    def changed(self) -> list[EmployerStats]:
        return [s for s in self.per_employer.values() if s.changed]

    @property
    def listings(self) -> int:
        return sum(s.listings for s in self.per_employer.values())


# -- politeness ---------------------------------------------------------------


class RobotsCache:
    """One robots.txt per host, fetched at most once per run.

    A host that cannot be reached for robots.txt is treated as ALLOWED. The
    alternative -- fail closed -- means a momentary blip silently drops an
    employer from the run and reports it as a policy decision, which is a
    worse failure than one extra request to a public careers page.
    """

    def __init__(self, session: requests.Session, timeout: int = 10):
        self.session = session
        self.timeout = timeout
        self._parsers: dict[str, Any] = {}

    def allowed(self, url: str, agent: str = USER_AGENT) -> bool:
        parsed = urlparse(url)
        if not parsed.scheme or not parsed.netloc:
            return False
        root = f"{parsed.scheme}://{parsed.netloc}"
        if root not in self._parsers:
            parser = urllib.robotparser.RobotFileParser()
            parser.set_url(urljoin(root, "/robots.txt"))
            try:
                resp = self.session.get(
                    urljoin(root, "/robots.txt"), timeout=self.timeout
                )
                if resp.status_code == 200:
                    parser.parse(resp.text.splitlines())
                else:
                    parser.parse([])        # no robots.txt == no restrictions
            except requests.RequestException:
                parser = None
            self._parsers[root] = parser
        parser = self._parsers[root]
        if parser is None:
            return True
        return parser.can_fetch(agent, url)


def _run_dir(run_id: str) -> Path:
    return WATCHLIST_DIR / run_id


def newest_cached_run() -> str | None:
    return newest_run(WATCHLIST_DIR)


def _cache(out_dir: Path | None, slug: str, suffix: str, body: str) -> None:
    """Write before parsing. A parser bug must never cost a second fetch."""
    if out_dir is None:
        return
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{slug}{suffix}").write_text(body, encoding="utf-8")


def _read_cache(run_dir: Path, slug: str, suffix: str) -> str | None:
    path = run_dir / f"{slug}{suffix}"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


# -- one employer -------------------------------------------------------------


class _Checker:
    def __init__(self, config: Config, store, session: requests.Session,
                 out_dir: Path | None, replay_dir: Path | None):
        self.config = config
        self.store = store
        self.session = session
        self.out_dir = out_dir
        self.replay_dir = replay_dir
        self.timeout = int(config.get("watchlist_check.timeout_seconds", 20))
        self.max_details = int(
            config.get("watchlist_check.max_detail_fetches_per_employer", 12)
        )
        self.search_terms = [
            str(t) for t in (config.get("watchlist_check.search_terms", []) or [])
        ]
        self.australia_only = bool(
            config.get("watchlist_check.australia_only", True)
        )
        self.max_local_results = int(
            config.get("watchlist_check.max_local_results", 60)
        )
        self.robots = RobotsCache(session, self.timeout)
        self.honour_robots = bool(config.get("watchlist_check.honour_robots", True))
        self.role_levels = RoleLevelClassifier(config)
        self._known: set[str] | None = None

    # -- transport -----------------------------------------------------------

    def _get(self, url: str, stats: EmployerStats, *, method: str = "GET",
             json_body=None, params=None) -> tuple[int | None, str | None]:
        if self.honour_robots and not self.robots.allowed(url):
            return None, None
        stats.calls += 1
        headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        if json_body is not None:
            headers["Accept"] = "application/json"
        resp = self.session.request(
            method, url, timeout=self.timeout, headers=headers,
            json=json_body, params=params,
        )
        stats.http_status = resp.status_code
        if resp.status_code != 200:
            return resp.status_code, None
        return resp.status_code, resp.text

    def _payload(self, slug: str, suffix: str, stats: EmployerStats, url: str,
                 **kwargs) -> Any:
        """Fetch-or-replay one JSON document, caching it before it is parsed."""
        if self.replay_dir is not None:
            body = _read_cache(self.replay_dir, slug, suffix)
        else:
            _status, body = self._get(url, stats, **kwargs)
            if body is not None:
                _cache(self.out_dir, slug, suffix, body)
        if not body:
            return None
        try:
            return json.loads(body)
        except ValueError:
            # 200 OK and not JSON. On 2026-09-19 every Workday tenant answered
            # its search API with an HTML page titled "Workday is currently
            # unavailable". Remembered, so check() can call it what it is.
            stats.api_garbled = True
            return None

    # -- the ladder ----------------------------------------------------------

    def _try_api(self, employer: Employer, stats: EmployerStats,
                 today: date) -> list[Job] | None:
        plan = jobposting.api_plan(employer.careers_url)
        if plan is None:
            return None
        stats.ats = plan.family

        jobs: list[Job] = []
        refs: dict[str, str] = {}
        seen: set[str] = set()
        #: source_ids the ATS itself said are in Australia (a country facet).
        confirmed: set[str] = set()
        for label, body in jobposting.search_bodies(plan, self.search_terms):
            payload = self._payload(
                employer.slug, f".api.{label}.json", stats, plan.url,
                method=plan.method, json_body=body or None,
                params=plan.params or None,
            )
            if payload is None:
                continue
            # The endpoint answered. Whether it had anything FOR US is a
            # separate question, and conflating the two is how "no Australian
            # roles" and "the endpoint broke" became indistinguishable.
            stats.api_responded = True
            found, found_refs = jobposting.parse_listing_payload(
                plan, payload, employer.name, today, employer.slug
            )
            local, local_refs = self._australian_pages(
                employer, plan, label, body, payload, stats, today
            )
            confirmed.update(job.source_ids for job in local)
            stats.confirmed_local = confirmed
            found = local + found
            found_refs = {**found_refs, **local_refs}
            # The searches overlap heavily -- "intern" and "student" return
            # much the same roles -- so merge on source_ids rather than
            # letting dedupe sort it out later at the cost of the detail
            # budget being spent twice on the same listing.
            for job in found:
                if job.source_ids in seen:
                    continue
                seen.add(job.source_ids)
                jobs.append(job)
            refs.update(found_refs)

        if not jobs:
            return None

        # BEFORE the detail calls, not after: a detail fetch spent on a role in
        # Beijing is a request that buys nothing, and the cap is small.
        jobs = self._australia_only(jobs, stats, confirmed)
        if not jobs:
            return None

        # Only Workday and SmartRecruiters need a second call per listing, and
        # only they get one. It is capped: an employer with 730 open roles must
        # not turn one careers check into 730 requests.
        #
        # Which listings get the budget matters more than the cap itself.
        # Workday's searchText is a full-text search over descriptions, so
        # asking for "intern" also returns every role whose ad says "internal"
        # or "international" -- Aurecon's 129 hits are mostly senior engineers.
        # Spending detail calls on those buys nothing: the role-level gate is
        # going to file them on the title alone. So the same classifier that
        # will judge them later picks the order now, cheaply and offline, and
        # among equals the listings we have never seen go first.
        if refs:
            known = self._known_source_ids()
            student_titles = self._student_titles(jobs)
            ordered = sorted(
                jobs,
                key=lambda j: (j.source_ids not in student_titles,
                               j.source_ids in known),
            )
            for job in ordered:
                if stats.details_fetched >= self.max_details:
                    break
                ref = refs.get(job.source_ids)
                if not ref:
                    continue
                url = jobposting.detail_url(plan, ref)
                if not url:
                    continue
                detail = self._payload(
                    employer.slug, f".detail.{_safe(job.source_ids)}.json", stats, url
                )
                stats.details_fetched += 1
                if detail is not None:
                    jobposting.apply_detail(plan.family, job, detail)
        return jobs

    def _australian_pages(self, employer: Employer, plan, label: str, body,
                          payload, stats: EmployerStats, today: date):
        """Re-ask a Workday search for its Australian results only.

        The first response says, in its own facets, how many of its matches
        are in Australia and what id filters to them. When that is more than
        zero, ask again with the facet applied and page through up to
        `max_local_results`. See jobposting.workday_country_facet for what
        the unfiltered newest-20 was costing.

        One extra request per search term that has Australian matches, and
        none otherwise. Old cached runs have no `.au` files, so a replay of
        one simply finds nothing here and keeps the unfiltered results.
        """
        if not self.australia_only or plan.family != jobposting.WORKDAY:
            return [], {}
        facet = jobposting.workday_country_facet(payload)
        if facet is None or facet[2] <= 0:
            return [], {}
        param, value_id, count = facet
        page = int((body or {}).get("limit") or 20)
        wanted = min(count, self.max_local_results)

        jobs: list[Job] = []
        refs: dict[str, str] = {}
        for offset in range(0, wanted, page):
            local = self._payload(
                employer.slug, f".api.{label}.au{offset}.json", stats, plan.url,
                method=plan.method,
                json_body=jobposting.with_facet(body or {}, param, value_id, offset),
                params=plan.params or None,
            )
            if local is None:
                break
            found, found_refs = jobposting.parse_listing_payload(
                plan, local, employer.name, today, employer.slug
            )
            if not found:
                break
            jobs.extend(found)
            refs.update(found_refs)
        return jobs, refs

    def _australia_only(self, jobs: list[Job], stats: EmployerStats,
                        confirmed: frozenset | set = frozenset()) -> list[Job]:
        """Drop listings that are not in Australia.

        Every other source in this project is already country-scoped: Adzuna
        is called against its AU endpoint, and the alert inboxes are fed by
        Australian saved searches. The watchlist is the first source that is
        not, because these are multinationals -- Boeing has 730 roles
        worldwide, ABB 2000, Bosch 4800. An unfiltered pass put 172 of 190 new
        rows in Pretoria, Petaling Jaya and Beijing, and buried the one in
        Sydney.

        This is scoping a source, not deleting data: the rows are declined at
        the door and never stored, exactly as Adzuna's non-AU results are
        never fetched. docs/plan.md s12's "interstate relocation: yes" is about
        Perth and Brisbane, not Pretoria.

        The test is src/normalise.py's location bucket, which is `unknown`
        precisely when it does not recognise an Australian city or state -- so
        the AU vocabulary lives in one place rather than being restated here.
        """
        if not jobs or not self.australia_only:
            return jobs
        # `confirmed` came back from the ATS's own country filter, which
        # outranks our reading of a location string: Workday shows some roles
        # as a bare site name ("Rydalmere") that normalise.py does not know.
        kept = [
            j for j in jobs
            if j.source_ids in confirmed
            or (j.location_bucket != "unknown"
                and not _names_another_country(j.location))
        ]
        stats.dropped_offshore += len(jobs) - len(kept)
        return kept

    def _student_titles(self, jobs: list[Job]) -> set[str]:
        """source_ids of the listings whose TITLE reads as student-level.

        Reuses src/rolelevel.py rather than keeping a second keyword list here
        -- the whole point of that module is knowing what a student role is
        called, and a private copy would drift from it the first time
        config.yaml's role-level patterns were tuned.
        """
        return {
            j.source_ids for j in jobs
            if self.role_levels.classify(j.title).level in SURFACED_LEVELS
        }

    def _known_source_ids(self) -> set[str]:
        """Every source id already stored, read once per pass.

        Split per id: a stored row that has merged with another source holds
        "adzuna:123,watchlist:abb:R1", and compared as that whole string no
        merged listing was ever "known" -- so the detail budget went to rows
        already described ahead of ones never seen.
        """
        if self._known is None:
            self._known = set()
            if self.store is not None:
                for job in self.store.all_jobs():
                    self._known |= job.source_id_set
        return self._known

    def _page(self, employer: Employer, stats: EmployerStats) -> str | None:
        if self.replay_dir is not None:
            return _read_cache(self.replay_dir, employer.slug, ".html")
        _status, body = self._get(employer.careers_url, stats)
        if body is not None:
            _cache(self.out_dir, employer.slug, ".html", body)
        return body

    def check(self, employer: Employer, today: date) -> tuple[list[Job], EmployerStats]:
        stats = EmployerStats(
            name=employer.name, slug=employer.slug, tier=employer.tier,
            url=employer.careers_url, mode=employer.mode,
            ats=jobposting.detect_ats(employer.careers_url) or "",
        )
        jobs: list[Job] = []
        html: str | None = None

        try:
            # Rung 1: a known ATS with a public JSON endpoint.
            if employer.mode in ("auto", "api"):
                found = self._try_api(employer, stats, today)
                if found:
                    jobs = found
                    stats.mode = "api"

            # An ATS that answers its JSON endpoint with a web page is DOWN.
            # Falling through from here hashed the outage page, recorded it as
            # the employer's new content, and reported ABB and Thales as
            # "changed" -- with a second false "changed" queued for when the
            # real page came back. An errored check leaves the stored hash
            # alone (Store.set_watchlist_state), which is what is wanted.
            if stats.api_garbled and not stats.api_responded:
                stats.error = "ATS answered with a web page, not JSON (outage?)"
                return [], stats

            # The page itself is still fetched even when the API worked: the
            # hash is what covers everything the API does not say, and it is
            # the only thing an `api` employer would otherwise have to fall
            # back on when the ATS endpoint changes shape.
            if employer.mode != "api" or not jobs:
                html = self._page(employer, stats)

            # Rung 2: schema.org/JobPosting embedded in the page.
            if not jobs and html and employer.mode in ("auto", "jsonld"):
                found = jobposting.parse_jsonld(
                    html, employer.name, employer.careers_url, today, employer.slug
                )
                if found:
                    jobs = found
                    stats.mode = "jsonld"

            # Rung 3: no extraction. The hash is the whole answer.
            # Reported as `hash` whatever config asked for -- an employer
            # configured `api` whose API gave nothing IS a hash-mode employer
            # this run, and saying otherwise hides the regression.
            if not jobs and not stats.api_responded:
                stats.mode = "hash"
            elif stats.api_responded:
                stats.mode = "api"

            jobs = self._australia_only(jobs, stats, stats.confirmed_local)

            # An employer whose ATS answered but whose roles are all offshore
            # is a working check with nothing to report, not a failure. Only a
            # genuine no-answer is an error -- otherwise `consecutive_errors`,
            # the rot detector, cries wolf every week for Boeing.
            if html is None and not jobs and not stats.api_responded:
                stats.error = (
                    f"no response (HTTP {stats.http_status})" if stats.http_status
                    else "no response"
                )
                return [], stats

        except requests.RequestException as exc:
            stats.error = str(exc)[:200]
            return [], stats
        except Exception as exc:               # a bad payload shape, not a crash
            stats.error = f"{type(exc).__name__}: {exc}"[:200]
            return [], stats

        stats.listings = len(jobs)
        stats.described = sum(1 for j in jobs if j.description_is_complete)
        self._record(employer, stats, html, jobs, today)
        return jobs, stats

    def _record(self, employer: Employer, stats: EmployerStats,
                html: str | None, jobs: list[Job], today: date) -> None:
        """Compare against the stored hash and write the new one.

        An `api` employer whose API answered never fetches the page, so there
        is no html to hash -- and this used to return here, leaving the seven
        Workday employers (Cochlear, ResMed, Thales, Boeing, ABB, Aurecon,
        SMEC) with no success ever written. Only the error path in fetch()
        wrote their state, so `consecutive_errors` climbed and was never
        reset, `last_checked` stayed stale, and the rot detector was inert for
        exactly the employers that produce the listings.

        Their listings are the honest analogue of the page hash, so that is
        what gets hashed. The two bases are not comparable, so the hash records
        which one it is and a switch between them reads as a new baseline
        rather than as a change -- an employer whose API breaks and falls back
        to the page must not also report "something changed at Cochlear".

        Stamped with `today` as fetch() resolved it, which on a replay is the
        cached run's date: `last_changed` is what the digest's "careers pages
        that changed" section reads, and a replay must not make an old change
        look like this week's.
        """
        if self.store is None:
            return
        if html is not None:
            digest = jobposting.content_hash(html)
        elif stats.api_responded:
            digest = _listings_hash(jobs)
        else:
            return
        prior = self.store.get_watchlist_state(employer.slug) or {}
        previous = prior.get("content_hash") or ""
        same_basis = previous.startswith(_API_HASH) == digest.startswith(_API_HASH)
        stats.first_seen = not previous or not same_basis
        stats.changed = bool(previous) and same_basis and previous != digest
        self.store.set_watchlist_state(
            employer.slug,
            url=employer.careers_url,
            content_hash=digest,
            checked=today,
            changed=stats.changed,
            http_status=stats.http_status,
            error=False,
            listing_count=stats.listings,
        )


#: Marks a hash taken over LISTINGS rather than over page text, so the two
#: are never compared with each other. See _Checker._record.
_API_HASH = "api:"


def _listings_hash(jobs: list[Job]) -> str:
    """A change flag for an employer whose page is never fetched.

    Keyed on identity and title only. The description, the posted date and
    the ordering of an ATS response all move on their own, and a hash that
    moves on its own is a "go look" the reader learns to ignore.
    """
    parts = sorted(f"{j.source_ids}|{j.title_norm or j.title}" for j in jobs)
    body = "\n".join(parts).encode("utf-8")
    return _API_HASH + sha256(body).hexdigest()


def _safe(value: str) -> str:
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in value)[:80]


# -- entry point --------------------------------------------------------------


def fetch(
    config: Config,
    store=None,
    *,
    replay: bool = False,
    only: set[str] | None = None,
    session: requests.Session | None = None,
) -> tuple[list[Job], WatchlistStats]:
    """Check every fetchable watchlist employer.

    replay=True re-parses the newest cached run and makes zero requests, which
    is what lets the extraction ladder be tuned without touching the network.
    """
    today = date.today()
    stats = WatchlistStats()
    employers = fetchable(config)
    if only:
        employers = [e for e in employers if e.name in only or e.slug in only]

    # Reported so the summary distinguishes "we chose not to" from "it broke".
    # An employer with no careers_url yet and one demoted to `skip` after the
    # probe found an unstable hash are different states and read differently.
    stats.skipped.extend(
        f"{e.name} ({'no url' if not e.careers_url else e.mode})"
        for e in all_employers(config) if not e.fetchable
    )

    if not employers:
        return [], stats

    out_dir = replay_dir = None
    if replay:
        run_id = newest_cached_run()
        if run_id is None:
            stats.errors.append(
                "--replay-watchlist requested but data/watchlist/ has no cached runs"
            )
            return [], stats
        stats.replayed_from = run_id
        replay_dir = _run_dir(run_id)
        today = run_date(run_id, today)   # when it was seen, not when replayed
    else:
        stats.run_id = new_run_id()
        out_dir = _run_dir(stats.run_id)

    sess = session or requests.Session()
    checker = _Checker(config, store, sess, out_dir, replay_dir)
    delay = float(config.get("watchlist_check.delay_seconds", 1.0))
    budget = float(config.get("watchlist_check.max_seconds", 240))
    started = time.monotonic()

    jobs: list[Job] = []
    for index, employer in enumerate(employers):
        if not replay and time.monotonic() - started > budget:
            # Whatever has been checked is already recorded and the rest keep
            # their previous hash, so the next run simply picks them up. A
            # partial pass is a normal outcome, not a failure.
            stats.hit_time_budget = True
            stats.skipped.extend(e.name for e in employers[index:])
            break
        found, employer_stats = checker.check(employer, today)
        stats.per_employer[employer.slug] = employer_stats
        if employer_stats.error:
            stats.errors.append(f"{employer.name}: {employer_stats.error}")
            if store is not None:
                store.set_watchlist_state(
                    employer.slug,
                    url=employer.careers_url,
                    content_hash="",
                    checked=today,
                    changed=False,
                    http_status=employer_stats.http_status,
                    error=True,
                )
        jobs.extend(found)
        if not replay and delay and index < len(employers) - 1:
            time.sleep(delay)

    _note_rot(stats, store, config, employers)
    return jobs, stats


def _note_rot(stats: WatchlistStats, store, config, checked) -> None:
    """Flag employers that have failed several runs running.

    A single error is normal -- a timeout, a deploy, a 502 -- and is already
    printed against the employer. What nothing reported was the *streak*, and
    a streak is the actual signal that an employer has silently dropped out.
    """
    if store is None:
        return
    threshold = int(config.get("watchlist_check.error_streak_warn", 3))
    if threshold <= 0:
        return
    names = {e.slug: e.name for e in checked}
    try:
        rows = store.all_watchlist_state()
    except Exception:                       # pre-Phase-9 store
        return
    for row in rows:
        streak = row.get("consecutive_errors") or 0
        if streak < threshold or row["slug"] not in names:
            continue
        # `last_checked` moves on an errored check too, so it is reported as
        # what it is -- when we last tried -- rather than as a last success,
        # which nothing records.
        stats.rotting.append(
            f"{names[row['slug']]} ({streak} runs failing, last tried "
            f"{row.get('last_checked') or 'never'})"
        )
