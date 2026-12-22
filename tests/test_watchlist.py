"""Phase 9: the employer watchlist checker.

Every fixture under tests/fixtures/watchlist/ is a REAL response captured from
the live public endpoint, in keeping with the rule the email parsers are held
to -- an earlier synthetic fixture in this project produced a parser that found
zero jobs in the real thing. Nothing here touches the network; the payloads are
replayed from disk.
"""

from __future__ import annotations

import json
import time
from datetime import date
from pathlib import Path

import pytest

from src.config import Config
from src.digest import changed_pages
from src.parsers import jobposting as jp
from src.store import Store
from src.watchlist import (
    employers,
    fetchable,
    matches,
    names,
    slugify,
)

FIXTURES = Path(__file__).parent / "fixtures" / "watchlist"
TODAY = date(2026, 8, 13)


def load(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


# -- the employer registry ----------------------------------------------------

class TestRegistry:
    """src/watchlist.py is the single list src/score.py, src/relevance.py and
    the checker all read. The string form has to keep working unchanged, or
    the refactor that introduced it silently rescored the whole store.
    """

    def test_bare_strings_still_work(self):
        config = Config({"watchlist": {"tier1": ["cochlear", "resmed"]}})
        assert names(config) == ["cochlear", "resmed"]
        assert [e.mode for e in employers(config)] == ["auto", "auto"]

    def test_mapping_form_carries_a_url(self):
        config = Config({"watchlist": {"tier1": [
            {"name": "Cochlear", "careers_url": "https://x/y", "mode": "api"},
        ]}})
        employer = employers(config)[0]
        assert employer.name == "cochlear"      # lower-cased for company_norm
        assert employer.careers_url == "https://x/y"
        assert employer.mode == "api"

    def test_both_forms_mix_in_one_tier(self):
        config = Config({"watchlist": {
            "tier1": ["cochlear", {"name": "resmed", "careers_url": "https://z"}],
            "tier2": ["arup"],
        }})
        assert names(config) == ["cochlear", "resmed", "arup"]
        assert [e.name for e in fetchable(config)] == ["resmed"]

    def test_an_unknown_mode_falls_back_to_auto_not_skip(self):
        """A typo must not quietly remove an employer from the run."""
        config = Config({"watchlist": {"tier1": [
            {"name": "cochlear", "careers_url": "https://x", "mode": "jsonld_"},
        ]}})
        assert employers(config)[0].mode == "auto"

    def test_skip_and_url_less_entries_are_not_fetched(self):
        config = Config({"watchlist": {"tier1": [
            "no-url-yet",
            {"name": "flaps", "careers_url": "https://x", "mode": "skip"},
            {"name": "good", "careers_url": "https://y"},
        ]}})
        assert [e.name for e in fetchable(config)] == ["good"]
        assert len(names(config)) == 3      # all three still score and stay relevant

    def test_duplicate_names_across_tiers_collapse(self):
        config = Config({"watchlist": {"tier1": ["abb"], "tier3": ["abb"]}})
        assert names(config) == ["abb"]

    @pytest.mark.parametrize("raw,expected", [
        ("BAE Systems", "bae-systems"),
        ("transport for nsw", "transport-for-nsw"),
        ("ABB", "abb"),
    ])
    def test_slugs_are_stable_and_filesystem_safe(self, raw, expected):
        assert slugify(raw) == expected


class TestMatching:
    """The list was shared; the MATCHER was not. src/score.py matched on word
    boundaries and src/relevance.py on raw containment, so `abb` matched
    "abbott" -- a real AU medical-device employer, and exactly this
    pipeline's catchment -- making it relevant by definition, gate bypassed,
    while scoring no watchlist bonus. Both readers now ask here.
    """

    LIST = ["abb", "bae systems", "cochlear"]

    @pytest.mark.parametrize("company_norm", [
        "abb", "abb australia", "abb group", "australia abb",
        "cochlear", "bae systems australia",
    ])
    def test_a_real_employer_matches(self, company_norm):
        assert matches(company_norm, self.LIST)

    @pytest.mark.parametrize("company_norm", [
        "abbott", "abbott laboratories", "cabbage patch kids",
        "cochlears", "abbey road studios", "",
    ])
    def test_a_word_it_merely_sits_inside_does_not(self, company_norm):
        assert matches(company_norm, self.LIST) is None

    def test_it_reports_which_employer_matched(self):
        assert matches("bae systems australia", self.LIST) == "bae systems"

    def test_an_empty_list_matches_nothing(self):
        assert matches("abb", []) is None
        assert matches("abb", None) is None


# -- ATS identification -------------------------------------------------------

class TestDetection:
    @pytest.mark.parametrize("url,family", [
        ("https://boeing.wd1.myworkdayjobs.com/en-US/EXTERNAL_CAREERS", jp.WORKDAY),
        ("https://aurecongroup.wd3.myworkdayjobs.com/aurecon", jp.WORKDAY),
        ("https://boards.greenhouse.io/stripe", jp.GREENHOUSE),
        ("https://job-boards.greenhouse.io/stripe", jp.GREENHOUSE),
        ("https://jobs.lever.co/leverdemo", jp.LEVER),
        ("https://careers.smartrecruiters.com/Visa", jp.SMARTRECRUITERS),
        ("https://cochlear.pageuppeople.com/", jp.PAGEUP),
        ("https://iworkfor.nsw.gov.au/jobs", jp.IWORKFORNSW),
    ])
    def test_known_hosts(self, url, family):
        assert jp.detect_ats(url) == family

    def test_an_ordinary_careers_page_is_not_an_ats(self):
        assert jp.detect_ats("https://www.ghd.com/en/careers") is None
        assert jp.api_plan("https://www.ghd.com/en/careers") is None

    def test_a_detected_ats_without_an_adapter_yields_no_plan(self):
        """Recognising PageUp is useful for the probe report; it does not
        imply we can call it."""
        assert jp.detect_ats("https://x.pageuppeople.com/") == jp.PAGEUP
        assert jp.api_plan("https://x.pageuppeople.com/") is None

    def test_workday_tenant_and_site_come_off_the_url(self):
        plan = jp.api_plan("https://aurecongroup.wd3.myworkdayjobs.com/aurecon")
        assert plan.url == (
            "https://aurecongroup.wd3.myworkdayjobs.com"
            "/wday/cxs/aurecongroup/aurecon/jobs"
        )

    def test_workday_optional_locale_segment(self):
        """Both /en-US/SITE and /SITE occur in the wild."""
        plan = jp.api_plan("https://boeing.wd1.myworkdayjobs.com/en-US/EXTERNAL_CAREERS")
        assert plan.context["site"] == "EXTERNAL_CAREERS"
        assert plan.context["locale"] == "en-US"


# -- search bodies ------------------------------------------------------------

class TestSearchBodies:
    def test_workday_searches_because_it_returns_only_20(self):
        plan = jp.api_plan("https://aurecongroup.wd3.myworkdayjobs.com/aurecon")
        bodies = jp.search_bodies(plan, ["intern", "vacation student"])
        assert [label for label, _ in bodies] == ["intern", "vacation-student"]
        assert bodies[0][1]["searchText"] == "intern"

    def test_greenhouse_returns_the_whole_board_so_never_searches(self):
        plan = jp.api_plan("https://boards.greenhouse.io/stripe")
        assert jp.search_bodies(plan, ["intern"]) == [("all", {})]


# -- real payloads ------------------------------------------------------------

class TestWorkday:
    @pytest.fixture
    def parsed(self):
        plan = jp.api_plan("https://aurecongroup.wd3.myworkdayjobs.com/aurecon")
        jobs, refs = jp.parse_listing_payload(
            plan, load("workday-list"), "aurecon", TODAY, "aurecon"
        )
        return plan, jobs, refs

    def test_listings_come_out(self, parsed):
        _plan, jobs, _refs = parsed
        assert jobs
        assert all(j.title and j.url for j in jobs)
        assert all(j.source == "watchlist" for j in jobs)
        assert all(j.source_ids.startswith("watchlist:aurecon:") for j in jobs)

    def test_the_list_call_never_claims_a_complete_description(self, parsed):
        """Workday's list response carries no description at all. Claiming
        otherwise is exactly how the classifier would start reading `open` out
        of a field that was never sent."""
        _plan, jobs, _refs = parsed
        assert all(not j.description_is_complete for j in jobs)
        assert all(j.description == "" for j in jobs)

    def test_every_listing_needs_a_detail_call(self, parsed):
        _plan, jobs, refs = parsed
        assert set(refs) == {j.source_ids for j in jobs}

    def test_the_detail_call_supplies_the_full_description(self, parsed):
        plan, jobs, refs = parsed
        job = jobs[0]
        jp.apply_detail(plan.family, job, load("workday-detail"))
        assert job.description_is_complete
        assert len(job.description) > 500
        assert "<p>" not in job.description       # arrives as HTML

    def test_the_detail_call_supplies_a_closing_date_when_there_is_one(self, parsed):
        """Adzuna has no expiry field at all and only 4 of 704 stored rows have
        a closing date, so this is the source that changes that -- but
        `endDate` is OPTIONAL. The captured fixture happens not to carry one,
        which is exactly why closing_date must stay None rather than being
        invented from startDate."""
        plan, jobs, _refs = parsed
        job = jobs[0]
        jp.apply_detail(plan.family, job, load("workday-detail"))
        assert job.closing_date is None
        assert job.posted_date == date(2026, 3, 11)

        with_deadline = {"jobPostingInfo": {"jobDescription": "<p>x</p>",
                                            "endDate": "2026-09-01"}}
        jp.apply_detail(plan.family, job, with_deadline)
        assert job.closing_date == date(2026, 9, 1)

    def test_a_missing_detail_payload_leaves_the_job_alone(self, parsed):
        plan, jobs, _refs = parsed
        job = jobs[0]
        jp.apply_detail(plan.family, job, None)
        assert not job.description_is_complete


class TestGreenhouse:
    @pytest.fixture
    def jobs(self):
        plan = jp.api_plan("https://boards.greenhouse.io/stripe")
        jobs, refs = jp.parse_listing_payload(
            plan, load("greenhouse-list"), "stripe", TODAY, "stripe"
        )
        assert refs == {}          # descriptions arrive in the list call
        return jobs

    def test_descriptions_arrive_complete_in_one_call(self, jobs):
        assert jobs
        assert all(j.description_is_complete for j in jobs)
        assert all(len(j.description) > 200 for j in jobs)

    def test_html_entities_and_tags_are_stripped(self, jobs):
        """Greenhouse returns the ad as entity-escaped HTML."""
        for job in jobs:
            assert "<p>" not in job.description
            assert "&lt;" not in job.description
            assert "&amp;" not in job.description


class TestLever:
    @pytest.fixture
    def jobs(self):
        plan = jp.api_plan("https://jobs.lever.co/leverdemo")
        jobs, refs = jp.parse_listing_payload(
            plan, load("lever-list"), "leverdemo", TODAY, "leverdemo"
        )
        assert refs == {}
        return jobs

    def test_a_bare_json_array_parses(self, jobs):
        """Lever returns a top-level list, not an object -- the only family
        that does."""
        assert len(jobs) == 3
        assert all(j.description_is_complete for j in jobs)

    def test_epoch_millis_become_a_date(self, jobs):
        assert all(isinstance(j.posted_date, date) for j in jobs)

    @pytest.mark.skipif(not hasattr(time, "tzset"),
                        reason="Windows cannot change the process time zone")
    def test_epoch_millis_are_read_in_sydney_time(self, monkeypatch):
        """Like every other date here -- not in whatever zone the host is
        set to. 14:30 UTC on 30 Sep is already 1 Oct in Sydney."""
        from datetime import datetime, timezone

        monkeypatch.setenv("TZ", "UTC")
        time.tzset()
        try:
            row = dict(load("lever-list")[0])
            row["createdAt"] = int(
                datetime(2026, 9, 30, 14, 30, tzinfo=timezone.utc).timestamp() * 1000)
            plan = jp.api_plan("https://jobs.lever.co/leverdemo")
            jobs, _refs = jp.parse_listing_payload(plan, [row], "leverdemo", TODAY,
                                                   "leverdemo")
        finally:
            monkeypatch.undo()
            time.tzset()
        assert jobs[0].posted_date == date(2026, 10, 1)


class TestSmartRecruiters:
    @pytest.fixture
    def parsed(self):
        plan = jp.api_plan("https://careers.smartrecruiters.com/Visa")
        jobs, refs = jp.parse_listing_payload(
            plan, load("smartrecruiters-list"), "visa", TODAY, "visa"
        )
        return plan, jobs, refs

    def test_the_list_is_incomplete_and_says_so(self, parsed):
        _plan, jobs, refs = parsed
        assert jobs
        assert all(not j.description_is_complete for j in jobs)
        assert set(refs) == {j.source_ids for j in jobs}

    def test_detail_reads_defaultjobad_as_well_as_jobad(self, parsed):
        plan, jobs, _refs = parsed
        job = jobs[0]
        jp.apply_detail(plan.family, job, load("smartrecruiters-detail"))
        # This posting's canonical URL replaces the one guessed from the slug.
        assert job.url.startswith("http")


# -- JSON-LD ------------------------------------------------------------------

JSONLD_PAGE = """
<html><head>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"JobPosting",
 "title":"Engineering Vacation Student",
 "description":"%s",
 "datePosted":"2026-08-01","validThrough":"2026-09-15",
 "hiringOrganization":{"@type":"Organization","name":"Cochlear"},
 "jobLocation":{"@type":"Place","address":{"@type":"PostalAddress",
   "addressLocality":"Macquarie Park","addressRegion":"NSW"}},
 "identifier":{"@type":"PropertyValue","value":"REQ-4242"}}
</script></head><body>listings</body></html>
""" % ("Applications are open to students at any stage of a relevant degree. " * 12)


class TestJsonLd:
    def test_a_full_posting_is_extracted(self):
        jobs = jp.parse_jsonld(JSONLD_PAGE, "cochlear", "https://x", TODAY, "cochlear")
        assert len(jobs) == 1
        job = jobs[0]
        assert job.title == "Engineering Vacation Student"
        assert job.company == "Cochlear"
        assert job.closing_date == date(2026, 9, 15)
        assert job.location_state == "nsw"        # normalised for matching
        assert job.source_ids == "watchlist:cochlear:REQ-4242"
        assert job.description_is_complete

    def test_a_teaser_description_does_not_claim_completeness(self):
        """Some sites emit JSON-LD with a one-line summary. Letting that count
        as a complete ad is how the eligibility classifier would go back to
        inferring `open` from silence."""
        page = JSONLD_PAGE.replace(
            "Applications are open to students at any stage of a relevant degree. " * 12,
            "Great opportunity!",
        )
        job = jp.parse_jsonld(page, "cochlear", "https://x", TODAY, "cochlear")[0]
        assert not job.description_is_complete

    def test_postings_nested_in_graph_are_found(self):
        page = (
            '<script type="application/ld+json">'
            '{"@graph":[{"@type":"WebSite"},'
            '{"@type":"JobPosting","title":"Intern","identifier":"1"}]}'
            "</script>"
        )
        assert len(jp.parse_jsonld(page, "x", "https://x", TODAY, "x")) == 1

    def test_one_malformed_block_does_not_cost_the_others(self):
        page = (
            '<script type="application/ld+json">{ not json </script>'
            '<script type="application/ld+json">'
            '{"@type":"JobPosting","title":"Cadet","identifier":"2"}</script>'
        )
        assert len(jp.parse_jsonld(page, "x", "https://x", TODAY, "x")) == 1

    def test_a_page_with_no_jsonld_yields_nothing_rather_than_raising(self):
        assert jp.jsonld_postings("<html><body>nothing here</body></html>") == []


# -- hashing ------------------------------------------------------------------

class TestHashing:
    """The single failure mode that makes this feature noise instead of signal
    is a hash that will not sit still.
    """

    def test_markup_churn_does_not_change_the_hash(self):
        a = '<div class="css-1a2b3c4d5e6f7a8b"><p>Graduate Engineer</p></div>'
        b = '<section class="zz9"><span>  Graduate Engineer  </span></section>'
        assert jp.content_hash(a) == jp.content_hash(b)

    def test_scripts_styles_and_comments_are_ignored(self):
        a = "<p>Roles</p><script>var csrf='deadbeefdeadbeef'</script>"
        b = "<p>Roles</p><style>.x{color:red}</style><!-- built 12:04 pm -->"
        assert jp.content_hash(a) == jp.content_hash(b)

    @pytest.mark.parametrize("volatile", [
        "a3f9c2b18e7d4a6f90b1c2d3",             # build id
        "2026-08-13T07:31:04Z",                 # render timestamp
        "550e8400-e29b-41d4-a716-446655440000",  # request uuid
        "1755069064",                           # epoch seconds
    ])
    def test_per_request_tokens_are_stripped(self, volatile):
        base = "<p>Vacation Program</p>"
        assert jp.content_hash(base) == jp.content_hash(f"{base}<p>{volatile}</p>")

    def test_a_real_content_change_does_change_the_hash(self):
        """The whole point. Stripping noise must not strip the signal."""
        before = "<ul><li>Graduate Engineer</li></ul>"
        after = "<ul><li>Graduate Engineer</li><li>Vacation Student 2027</li></ul>"
        assert jp.content_hash(before) != jp.content_hash(after)


# -- watchlist_state ----------------------------------------------------------

class TestWatchlistState:
    @pytest.fixture
    def store(self, tmp_path):
        s = Store(tmp_path / "jobs.db")
        yield s
        s.close()

    def test_first_sight_is_a_baseline_not_a_change(self, store):
        assert store.get_watchlist_state("cochlear") is None
        store.set_watchlist_state(
            "cochlear", url="https://x", content_hash="aaa",
            checked=TODAY, changed=False, listing_count=0,
        )
        row = store.get_watchlist_state("cochlear")
        assert row["content_hash"] == "aaa"
        assert row["last_changed"] is None      # nothing to compare against yet

    def test_a_change_records_when(self, store):
        store.set_watchlist_state("cochlear", url="https://x", content_hash="aaa",
                                  checked=date(2026, 8, 1), changed=False)
        store.set_watchlist_state("cochlear", url="https://x", content_hash="bbb",
                                  checked=TODAY, changed=True, listing_count=3)
        row = store.get_watchlist_state("cochlear")
        assert row["last_changed"] == TODAY.isoformat()
        assert row["listing_count"] == 3

    def test_consecutive_errors_climb_then_reset(self, store):
        for _ in range(3):
            store.set_watchlist_state("abb", url="https://x", content_hash="",
                                      checked=TODAY, changed=False, error=True)
        assert store.get_watchlist_state("abb")["consecutive_errors"] == 3
        store.set_watchlist_state("abb", url="https://x", content_hash="ccc",
                                  checked=TODAY, changed=False)
        assert store.get_watchlist_state("abb")["consecutive_errors"] == 0

    def test_an_error_does_not_overwrite_a_good_hash(self, store):
        """Hashing a 404 body would report `changed` twice: once when the site
        broke and again when it came back."""
        store.set_watchlist_state("abb", url="https://x", content_hash="good",
                                  checked=date(2026, 8, 1), changed=False)
        store.set_watchlist_state("abb", url="https://x", content_hash="",
                                  checked=TODAY, changed=False, error=True)
        assert store.get_watchlist_state("abb")["content_hash"] == "good"

    def test_all_state_is_listed_for_the_digest(self, store):
        store.set_watchlist_state("b", url="https://b", content_hash="1",
                                  checked=TODAY, changed=False)
        store.set_watchlist_state("a", url="https://a", content_hash="2",
                                  checked=TODAY, changed=False)
        assert [r["slug"] for r in store.all_watchlist_state()] == ["a", "b"]


# -- the digest section -------------------------------------------------------

class TestChangedPagesSection:
    @pytest.fixture
    def store(self, tmp_path):
        s = Store(tmp_path / "jobs.db")
        yield s
        s.close()

    @pytest.fixture
    def config(self):
        return Config({"watchlist": {"tier1": [
            {"name": "cochlear", "careers_url": "https://cochlear/careers"},
            {"name": "abb", "careers_url": "https://abb/careers"},
        ]}})

    def test_a_changed_hash_only_page_is_reported(self, store, config):
        store.set_watchlist_state("cochlear", url="https://cochlear/careers",
                                  content_hash="a", checked=date(2026, 8, 1),
                                  changed=False)
        store.set_watchlist_state("cochlear", url="https://cochlear/careers",
                                  content_hash="b", checked=TODAY, changed=True)
        pages = changed_pages(store, config, today=TODAY, since=date(2026, 8, 6))
        assert [p.name for p in pages] == ["cochlear"]

    def test_a_page_we_could_read_listings_off_is_not_repeated(self, store, config):
        """Its listings already rank in the sections above. Repeating it as a
        bare "go look" reads as if they had been missed."""
        store.set_watchlist_state("abb", url="https://abb/careers",
                                  content_hash="a", checked=date(2026, 8, 1),
                                  changed=False)
        store.set_watchlist_state("abb", url="https://abb/careers",
                                  content_hash="b", checked=TODAY, changed=True,
                                  listing_count=7)
        assert changed_pages(store, config, today=TODAY, since=date(2026, 8, 6)) == []

    def test_changes_older_than_the_last_digest_are_not_repeated(self, store, config):
        store.set_watchlist_state("cochlear", url="https://c", content_hash="a",
                                  checked=date(2026, 7, 1), changed=False)
        store.set_watchlist_state("cochlear", url="https://c", content_hash="b",
                                  checked=date(2026, 7, 2), changed=True)
        assert changed_pages(store, config, today=TODAY, since=date(2026, 8, 6)) == []

    def test_with_no_previous_digest_it_looks_back_a_week_not_forever(
        self, store, config
    ):
        store.set_watchlist_state("cochlear", url="https://c", content_hash="a",
                                  checked=date(2026, 5, 1), changed=False)
        store.set_watchlist_state("cochlear", url="https://c", content_hash="b",
                                  checked=date(2026, 5, 2), changed=True)
        assert changed_pages(store, config, today=TODAY, since=None) == []

    def test_the_section_is_capped(self, store):
        config = Config({
            "watchlist_check": {"digest_limit": 2},
            "watchlist": {"tier1": [
                {"name": f"e{i}", "careers_url": f"https://e{i}"} for i in range(5)
            ]},
        })
        for i in range(5):
            store.set_watchlist_state(f"e{i}", url=f"https://e{i}", content_hash="a",
                                      checked=date(2026, 8, 1), changed=False)
            store.set_watchlist_state(f"e{i}", url=f"https://e{i}", content_hash="b",
                                      checked=TODAY, changed=True)
        assert len(changed_pages(store, config, today=TODAY,
                                 since=date(2026, 8, 6))) == 2


# -- the run ------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code=200, text="", payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = text if payload is None else json.dumps(payload)

    def json(self):
        return json.loads(self.text)


class FakeSession:
    """Serves canned responses by URL substring. Records every call so the
    politeness guarantees can be asserted on rather than assumed."""

    def __init__(self, routes: dict[str, FakeResponse], default=None):
        self.routes = routes
        self.default = default or FakeResponse(404, "not found")
        self.calls: list[tuple[str, str]] = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        for fragment, response in self.routes.items():
            if fragment in url:
                return response
        return self.default

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)


ROBOTS_ALLOW_ALL = FakeResponse(200, "User-agent: *\nAllow: /\n")


def _config(**overrides):
    # australia_only defaults OFF here so each test is about one thing: the
    # captured Greenhouse/SmartRecruiters boards are US-based, and leaving the
    # filter on would make every caching and robots test fail for a reason
    # that has nothing to do with what it is asserting. The filter has its own
    # tests below.
    base = {
        "watchlist_check": {"delay_seconds": 0, "honour_robots": True,
                            "max_detail_fetches_per_employer": 2,
                            "australia_only": False, "search_terms": []},
        "watchlist": {"tier1": [
            {"name": "stripe", "careers_url": "https://boards.greenhouse.io/stripe"},
        ]},
    }
    base.update(overrides)
    return Config(base)


class TestFetch:
    @pytest.fixture
    def store(self, tmp_path):
        s = Store(tmp_path / "jobs.db")
        yield s
        s.close()

    def test_an_api_employer_yields_jobs_and_a_baseline_hash(self, store, tmp_path,
                                                             monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "boards-api.greenhouse.io": FakeResponse(payload=load("greenhouse-list")),
            "boards.greenhouse.io": FakeResponse(200, "<html><p>Jobs</p></html>"),
        })
        jobs, stats = wl.fetch(_config(), store, session=session)

        assert jobs and all(j.source == "watchlist" for j in jobs)
        employer_stats = stats.per_employer["stripe"]
        assert employer_stats.mode == "api"
        assert employer_stats.described == len(jobs)
        # First sight of an employer is a baseline, never a "changed" report.
        assert employer_stats.first_seen and not employer_stats.changed

    def test_the_second_run_detects_a_real_change(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")

        def run(page_html):
            session = FakeSession({
                "robots.txt": ROBOTS_ALLOW_ALL,
                "boards-api.greenhouse.io": FakeResponse(
                    payload=load("greenhouse-list")),
                "boards.greenhouse.io": FakeResponse(200, page_html),
            })
            return wl.fetch(_config(), store, session=session)[1]

        assert not run("<p>Jobs</p>").per_employer["stripe"].changed
        assert not run("<p>Jobs</p>").per_employer["stripe"].changed   # stable
        assert run("<p>Jobs</p><p>Vacation 2027</p>").per_employer["stripe"].changed

    def test_robots_disallow_stops_the_fetch(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        session = FakeSession({
            "robots.txt": FakeResponse(200, "User-agent: *\nDisallow: /\n"),
        })
        jobs, stats = wl.fetch(_config(), store, session=session)
        assert jobs == []
        assert stats.per_employer["stripe"].error
        # Nothing but robots.txt was ever requested.
        assert all("robots.txt" in url for _method, url in session.calls)

    def test_an_unreachable_employer_is_reported_not_raised(self, store, tmp_path,
                                                            monkeypatch):
        import requests

        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")

        class Boom(FakeSession):
            def request(self, method, url, **kwargs):
                if "robots" in url:
                    return ROBOTS_ALLOW_ALL
                raise requests.ConnectionError("host is down")

        jobs, stats = wl.fetch(_config(), store, session=Boom({}))
        assert jobs == []
        assert "host is down" in stats.per_employer["stripe"].error
        assert store.get_watchlist_state("stripe")["consecutive_errors"] == 1

    def test_responses_are_cached_before_they_are_parsed(self, store, tmp_path,
                                                         monkeypatch):
        """--replay-watchlist depends on this, exactly as --replay depends on
        data/raw/."""
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "boards-api.greenhouse.io": FakeResponse(payload=load("greenhouse-list")),
            "boards.greenhouse.io": FakeResponse(200, "<html>Jobs</html>"),
        })
        _jobs, stats = wl.fetch(_config(), store, session=session)
        cached = sorted(p.name for p in (tmp_path / "watchlist" / stats.run_id).iterdir())
        assert cached == ["stripe.api.all.json", "stripe.html"]

    def test_replay_makes_no_requests_at_all(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        live = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "boards-api.greenhouse.io": FakeResponse(payload=load("greenhouse-list")),
            "boards.greenhouse.io": FakeResponse(200, "<html>Jobs</html>"),
        })
        first, _ = wl.fetch(_config(), store, session=live)

        replay = FakeSession({})
        jobs, stats = wl.fetch(_config(), store, replay=True, session=replay)
        assert replay.calls == []
        assert stats.replayed
        assert len(jobs) == len(first)

    def test_a_jsonld_page_is_the_second_rung(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(watchlist={"tier1": [
            {"name": "cochlear", "careers_url": "https://www.cochlear.com/careers"},
        ]})
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "cochlear.com": FakeResponse(200, JSONLD_PAGE),
        })
        jobs, stats = wl.fetch(config, store, session=session)
        assert stats.per_employer["cochlear"].mode == "jsonld"
        assert [j.title for j in jobs] == ["Engineering Vacation Student"]

    def test_an_unparseable_page_falls_back_to_hash_mode(self, store, tmp_path,
                                                         monkeypatch):
        """docs/plan.md s6's original design, and still the right answer for a
        JavaScript-only careers page."""
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(watchlist={"tier1": [
            {"name": "ghd", "careers_url": "https://www.ghd.com/en/careers"},
        ]})
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "ghd.com": FakeResponse(200, "<html><body><div id=app></div></body></html>"),
        })
        jobs, stats = wl.fetch(config, store, session=session)
        assert jobs == []
        assert stats.per_employer["ghd"].mode == "hash"
        assert not stats.per_employer["ghd"].error       # not a failure
        assert store.get_watchlist_state("ghd")["content_hash"]

    def test_employers_with_no_url_are_reported_as_not_checked(self, store, tmp_path,
                                                               monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(watchlist={"tier1": [
            "cochlear",
            {"name": "stripe", "careers_url": "https://boards.greenhouse.io/stripe"},
        ]})
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "boards-api.greenhouse.io": FakeResponse(payload=load("greenhouse-list")),
            "boards.greenhouse.io": FakeResponse(200, "<html>Jobs</html>"),
        })
        _jobs, stats = wl.fetch(config, store, session=session)
        assert stats.skipped == ["cochlear (no url)"]
        assert set(stats.per_employer) == {"stripe"}

    def test_offshore_listings_are_declined_at_the_door(self, store, tmp_path,
                                                        monkeypatch):
        """These are multinationals. Unfiltered, Boeing/ABB/Bosch/SMEC put 172
        of 190 new rows in Pretoria and Petaling Jaya and buried the one in
        Sydney. Every other source is already country-scoped, so this is too.
        """
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        page = JSONLD_PAGE.replace("Macquarie Park", "Petaling Jaya").replace(
            '"addressRegion":"NSW"', '"addressRegion":"Selangor"'
        )
        config = _config(
            watchlist_check={"delay_seconds": 0, "australia_only": True,
                             "search_terms": []},
            watchlist={"tier1": [
                {"name": "abb", "careers_url": "https://www.abb.com/careers"},
            ]},
        )
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "abb.com": FakeResponse(200, page),
        })
        jobs, stats = wl.fetch(config, store, session=session)
        assert jobs == []
        assert stats.per_employer["abb"].dropped_offshore == 1

    def test_australian_listings_survive_the_filter(self, store, tmp_path,
                                                    monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(
            watchlist_check={"delay_seconds": 0, "australia_only": True,
                             "search_terms": []},
            watchlist={"tier1": [
                {"name": "cochlear",
                 "careers_url": "https://www.cochlear.com/careers"},
            ]},
        )
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "cochlear.com": FakeResponse(200, JSONLD_PAGE),
        })
        jobs, stats = wl.fetch(config, store, session=session)
        assert len(jobs) == 1
        assert stats.per_employer["cochlear"].dropped_offshore == 0

    @pytest.mark.parametrize("location,offshore", [
        # The collision that made this necessary: a Boeing role in Washington
        # State parsed as Western Australia and reached the digest.
        ("USA - Everett, WA", True),
        ("GBR - Bristol, UK", True),
        ("Xiamen-Fujian-China", True),
        ("New Zealand - Auckland", True),
        ("AUS - Brisbane, QLD", False),
        ("Sydney, NSW", False),
        ("Perth", False),
    ])
    def test_a_country_name_beats_ambiguous_state_letters(self, location, offshore):
        from src.ingest.watchlist import _names_another_country

        assert _names_another_country(location) is offshore

    def test_an_all_offshore_employer_is_not_an_error(self, store, tmp_path,
                                                      monkeypatch):
        """Boeing and ABB answer fine and have no Australian student roles most
        weeks. Counting that as a failure would make consecutive_errors -- the
        rot detector -- cry wolf every run, which is exactly how a real
        breakage gets ignored."""
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(
            watchlist_check={"delay_seconds": 0, "australia_only": True,
                             "search_terms": []},
            watchlist={"tier1": [
                {"name": "stripe",
                 "careers_url": "https://boards.greenhouse.io/stripe"},
            ]},
        )
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "boards-api.greenhouse.io": FakeResponse(payload=load("greenhouse-list")),
            "boards.greenhouse.io": FakeResponse(200, "<html>Jobs</html>"),
        })
        jobs, stats = wl.fetch(config, store, session=session)

        employer_stats = stats.per_employer["stripe"]
        assert jobs == []                       # the board is US-based
        assert employer_stats.dropped_offshore > 0
        assert not employer_stats.error
        assert employer_stats.mode == "api"     # not demoted to hash
        assert store.get_watchlist_state("stripe")["consecutive_errors"] == 0

    def test_the_filter_can_be_turned_off(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(
            watchlist_check={"delay_seconds": 0, "australia_only": False,
                             "search_terms": []},
            watchlist={"tier1": [
                {"name": "abb", "careers_url": "https://www.abb.com/careers"},
            ]},
        )
        page = JSONLD_PAGE.replace("Macquarie Park", "Petaling Jaya").replace(
            '"addressRegion":"NSW"', '"addressRegion":"Selangor"'
        )
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "abb.com": FakeResponse(200, page),
        })
        jobs, _stats = wl.fetch(config, store, session=session)
        assert len(jobs) == 1

    def test_an_api_employer_that_returns_nothing_reports_as_hash(
        self, store, tmp_path, monkeypatch
    ):
        """Bosch: api.smartrecruiters.com/robots.txt disallows everything bar
        LinkedInBot, so the API yields nothing and the page hash is the whole
        output. Reporting it as `api` would hide that."""
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(watchlist={"tier1": [
            {"name": "bosch", "careers_url": "https://careers.smartrecruiters.com/B",
             "mode": "api"},
        ]})
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "api.smartrecruiters.com": FakeResponse(403, "denied"),
            "careers.smartrecruiters.com": FakeResponse(200, "<p>Jobs</p>"),
        })
        _jobs, stats = wl.fetch(config, store, session=session)
        assert stats.per_employer["bosch"].mode == "hash"
        assert not stats.per_employer["bosch"].error

    def test_the_detail_budget_is_capped(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        config = _config(watchlist={"tier1": [
            {"name": "visa", "careers_url": "https://careers.smartrecruiters.com/Visa"},
        ]})
        session = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "/postings/": FakeResponse(payload=load("smartrecruiters-detail")),
            "api.smartrecruiters.com": FakeResponse(
                payload=load("smartrecruiters-list")),
            "smartrecruiters.com": FakeResponse(200, "<html>Jobs</html>"),
        })
        _jobs, stats = wl.fetch(config, store, session=session)
        assert stats.per_employer["visa"].details_fetched <= 2


# -- the rot detector ---------------------------------------------------------

class TestApiEmployersRecordSuccess:
    """The seven Workday employers (Cochlear, ResMed, Thales, Boeing, ABB,
    Aurecon, SMEC) never fetch a page when their API answers, so `_record`
    used to return without writing anything. Only the error path wrote their
    state: `consecutive_errors` climbed and was never reset, `last_checked`
    stayed stale, and the rot detector was inert for exactly the employers
    that produce the listings.
    """

    @pytest.fixture
    def store(self, tmp_path):
        s = Store(tmp_path / "jobs.db")
        yield s
        s.close()

    def _config(self, **extra):
        check = {"delay_seconds": 0, "honour_robots": True,
                 "max_detail_fetches_per_employer": 2,
                 "australia_only": False, "search_terms": []}
        check.update(extra)
        return Config({
            "watchlist_check": check,
            "watchlist": {"tier1": [
                {"name": "stripe", "careers_url": "https://boards.greenhouse.io/stripe",
                 "mode": "api"},
            ]},
        })

    def _session(self, payload=None):
        return FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "boards-api.greenhouse.io": FakeResponse(
                payload=payload if payload is not None else load("greenhouse-list")),
            "boards.greenhouse.io": FakeResponse(200, "<html><p>Jobs</p></html>"),
        })

    def test_a_successful_api_check_is_recorded(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        jobs, _stats = wl.fetch(self._config(), store, session=self._session())

        state = store.get_watchlist_state("stripe")
        assert state is not None, "an api-mode success must write state"
        assert state["last_checked"] == date.today().isoformat()
        assert state["listing_count"] == len(jobs)
        assert state["consecutive_errors"] == 0
        assert state["content_hash"].startswith("api:")

    def test_a_replay_stamps_the_cached_runs_date(self, store, tmp_path, monkeypatch):
        """`last_checked` and `last_changed` are what the digest's "careers
        pages that changed" reads. A replay stamped them with today, so an
        old cache replayed against the store made an old change this week's."""
        from src.ingest import watchlist as wl

        cache = tmp_path / "watchlist"
        monkeypatch.setattr(wl, "WATCHLIST_DIR", cache)
        wl.fetch(self._config(), None, session=self._session())      # fills the cache
        (run,) = cache.iterdir()
        run.rename(cache / "20260901T000000Z")                       # 10:00 on 1 Sep, Sydney

        _jobs, stats = wl.fetch(self._config(), store, replay=True)

        assert stats.replayed_from == "20260901T000000Z"
        assert store.get_watchlist_state("stripe")["last_checked"] == "2026-09-01"

    def test_the_page_is_still_not_fetched(self, store, tmp_path, monkeypatch):
        """Recording state must not cost a request the mode exists to avoid."""
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        session = self._session()
        wl.fetch(self._config(), store, session=session)
        assert not any(url == "https://boards.greenhouse.io/stripe"
                       for _method, url in session.calls)

    def test_a_success_resets_a_climbing_error_count(self, store, tmp_path,
                                                     monkeypatch):
        import requests

        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")

        class Down(FakeSession):
            def request(self, method, url, **kwargs):
                if "robots" in url:
                    return ROBOTS_ALLOW_ALL
                raise requests.ConnectionError("host is down")

        for _ in range(3):
            wl.fetch(self._config(), store, session=Down({}))
        assert store.get_watchlist_state("stripe")["consecutive_errors"] == 3

        wl.fetch(self._config(), store, session=self._session())
        assert store.get_watchlist_state("stripe")["consecutive_errors"] == 0

    def test_the_listings_are_the_change_flag_when_the_page_is_never_read(
        self, store, tmp_path, monkeypatch
    ):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        payload = load("greenhouse-list")

        first = wl.fetch(self._config(), store, session=self._session(payload))[1]
        assert first.per_employer["stripe"].first_seen
        assert not first.per_employer["stripe"].changed

        again = wl.fetch(self._config(), store, session=self._session(payload))[1]
        assert not again.per_employer["stripe"].changed, "an identical board is stable"

        fewer = json.loads(json.dumps(payload))
        fewer["jobs"] = fewer["jobs"][:-1]
        moved = wl.fetch(self._config(), store, session=self._session(fewer))[1]
        assert moved.per_employer["stripe"].changed

    def test_a_page_hash_and_a_listing_hash_are_never_compared(
        self, store, tmp_path, monkeypatch
    ):
        """An api employer whose API breaks falls back to the page. That is a
        different question with a different answer, so it reads as a new
        baseline rather than as "something changed at Cochlear"."""
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        wl.fetch(self._config(), store, session=self._session())

        broken = FakeSession({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "boards-api.greenhouse.io": FakeResponse(500, "upstream error"),
            "boards.greenhouse.io": FakeResponse(200, "<html><p>Jobs</p></html>"),
        })
        stats = wl.fetch(self._config(), store, session=broken)[1]
        assert stats.per_employer["stripe"].first_seen
        assert not stats.per_employer["stripe"].changed

    def test_a_failing_streak_is_surfaced(self, store, tmp_path, monkeypatch):
        """`consecutive_errors` was recorded faithfully and read by nothing.
        One error is a timeout; several runs running is an employer that has
        silently dropped out."""
        import requests

        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")

        class Down(FakeSession):
            def request(self, method, url, **kwargs):
                if "robots" in url:
                    return ROBOTS_ALLOW_ALL
                raise requests.ConnectionError("host is down")

        config = self._config(error_streak_warn=3)
        for run in range(1, 5):
            stats = wl.fetch(config, store, session=Down({}))[1]
            if run < 3:
                assert stats.rotting == [], "one bad run is a timeout, not rot"
        assert stats.rotting and "stripe" in stats.rotting[0]
        assert "4 runs failing" in stats.rotting[0]

    def test_a_healthy_employer_is_never_flagged(self, store, tmp_path, monkeypatch):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        stats = wl.fetch(self._config(), store, session=self._session())[1]
        assert stats.rotting == []


# -- Workday: ask for Australia, do not hope it is in the newest twenty -------

class TestWorkdayCountryFacet:
    """Payloads are REAL: data/watchlist/20260919T015943Z, copied unedited."""

    def test_the_facet_is_read_from_the_response_not_hardcoded(self):
        from src.parsers.jobposting import workday_country_facet

        param, value_id, count = workday_country_facet(load("workday-abb-intern"))
        assert param == "locationCountry"
        assert value_id == "d903bb3fedad45039383f6de334ad4db"
        assert count == 3                       # of 1,069 worldwide

    def test_no_australian_matches_means_no_facet(self):
        from src.parsers.jobposting import workday_country_facet

        assert workday_country_facet(load("workday-abb-cadet")) is None
        assert workday_country_facet({}) is None
        assert workday_country_facet(None) is None

    def test_with_facet_keeps_the_search_and_adds_the_filter(self):
        from src.parsers.jobposting import with_facet

        body = {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "intern"}
        out = with_facet(body, "locationCountry", "abc", offset=20)
        assert out == {"appliedFacets": {"locationCountry": ["abc"]}, "limit": 20,
                       "offset": 20, "searchText": "intern"}
        assert body["appliedFacets"] == {}      # not mutated

    @pytest.fixture
    def store(self, tmp_path):
        s = Store(tmp_path / "jobs.db")
        yield s
        s.close()

    def _run(self, store, tmp_path, monkeypatch, *, australia_only=True):
        from src.ingest import watchlist as wl

        monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
        bodies = []

        class Recording(FakeSession):
            def request(self, method, url, **kwargs):
                if kwargs.get("json") is not None:
                    bodies.append(kwargs["json"])
                return super().request(method, url, **kwargs)

        session = Recording({
            "robots.txt": ROBOTS_ALLOW_ALL,
            "/wday/cxs/": FakeResponse(payload=load("workday-abb-intern")),
            "abb.wd3": FakeResponse(200, "<html><p>Careers</p></html>"),
        })
        config = Config({
            "watchlist_check": {"delay_seconds": 0, "honour_robots": True,
                                "max_detail_fetches_per_employer": 0,
                                "australia_only": australia_only,
                                "search_terms": ["intern"],
                                "max_local_results": 60},
            "watchlist": {"tier1": [{
                "name": "abb",
                "careers_url": "https://abb.wd3.myworkdayjobs.com/External_Career_Page",
            }]},
        })
        _jobs, stats = wl.fetch(config, store, session=session)
        return bodies, stats

    def test_a_search_with_local_matches_is_reissued_filtered_to_them(
        self, store, tmp_path, monkeypatch
    ):
        bodies, stats = self._run(store, tmp_path, monkeypatch)
        assert bodies[0]["appliedFacets"] == {}
        assert bodies[1]["appliedFacets"] == {
            "locationCountry": ["d903bb3fedad45039383f6de334ad4db"]
        }
        assert bodies[1]["searchText"] == "intern"
        # 3 Australian matches fit one page of 20: exactly one extra request.
        assert len(bodies) == 2
        assert next(iter(stats.per_employer.values())).api_responded is True

    def test_nothing_extra_is_requested_when_the_filter_is_off(
        self, store, tmp_path, monkeypatch
    ):
        bodies, _ = self._run(store, tmp_path, monkeypatch, australia_only=False)
        assert len(bodies) == 1

    def test_a_row_the_ats_placed_in_australia_survives_an_unknown_location(self):
        """Workday shows some roles as a bare site name normalise.py does not
        know. The ATS's own country filter outranks our reading of a string."""
        from src.ingest.watchlist import EmployerStats, _Checker
        from src.models import Job

        checker = _Checker.__new__(_Checker)
        checker.australia_only = True
        here = Job(title="Intern", source_ids="watchlist:abb:1",
                   location="Rydalmere Site 4", location_bucket="unknown")
        there = Job(title="Intern", source_ids="watchlist:abb:2",
                    location="Rydalmere Site 4", location_bucket="unknown")
        stats = EmployerStats(name="abb", slug="abb")
        kept = checker._australia_only([here, there], stats, {"watchlist:abb:1"})
        assert kept == [here]
        assert stats.dropped_offshore == 1


def test_an_ats_deadline_is_read_in_sydney_not_in_the_senders_offset():
    """Every date in this system is Sydney-local. 14:00Z on the 30th is
    already the 1st here -- a day out on the field the urgent alert runs on."""
    from src.parsers.jobposting import _parse_date

    assert _parse_date("2026-09-30T14:00:00Z") == date(2026, 10, 1)
    assert _parse_date("2026-09-30T01:00:00Z") == date(2026, 9, 30)
    assert _parse_date("2026-09-30T23:59:00+10:00") == date(2026, 9, 30)
    assert _parse_date("2026-09-30") == date(2026, 9, 30)      # naive: as written


def test_an_ats_outage_page_is_an_error_not_a_page_change(tmp_path, monkeypatch):
    """REAL response, 2026-09-19: every Workday tenant answered its search API
    with HTTP 200 and an HTML page, "Workday is currently unavailable". The
    checker hashed it, stored it as the employer's content and reported ABB
    and Thales as changed."""
    from src.ingest import watchlist as wl

    monkeypatch.setattr(wl, "WATCHLIST_DIR", tmp_path / "watchlist")
    outage = (FIXTURES / "workday-outage.html").read_text(encoding="utf-8")
    assert "Workday is currently unavailable" in outage
    session = FakeSession({
        "robots.txt": ROBOTS_ALLOW_ALL,
        "myworkdayjobs.com": FakeResponse(200, outage),
    })
    config = Config({
        "watchlist_check": {"delay_seconds": 0, "search_terms": ["intern"]},
        "watchlist": {"tier1": [{
            "name": "smec", "mode": "api",
            "careers_url": "https://smec.wd3.myworkdayjobs.com/SMEC_Careers",
        }]},
    })
    store = Store(tmp_path / "jobs.db")
    try:
        store.set_watchlist_state("smec", url="x", content_hash="api:good",
                                  checked=date(2026, 9, 17), changed=False,
                                  listing_count=12)
        jobs, stats = wl.fetch(config, store, session=session)
        employer = stats.per_employer["smec"]
        assert jobs == []
        assert "not JSON" in employer.error
        assert employer.changed is False
        state = store.get_watchlist_state("smec")
        assert state["content_hash"] == "api:good"      # the good hash survives
        assert state["listing_count"] == 12
        assert state["consecutive_errors"] == 1
    finally:
        store.close()


def test_a_merged_row_still_counts_as_already_known(tmp_path):
    """The detail budget goes to listings never seen before ones already
    described. A stored row that has merged with another source holds both
    ids in one comma-joined string, and compared whole it was never known."""
    from src.ingest import watchlist as wl
    from src.models import Job

    store = Store(tmp_path / "jobs.db")
    try:
        store.insert(Job(title="Intern", source_ids="adzuna:1,watchlist:abb:R1"))
        store.conn.commit()
        checker = wl._Checker(_config(), store, FakeSession({}), None, None)
        known = checker._known_source_ids()
    finally:
        store.close()
    assert "watchlist:abb:R1" in known and "adzuna:1" in known
