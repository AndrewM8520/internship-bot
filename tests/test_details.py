"""The LinkedIn full-text pass (src/ingest/details.py).

The page fixture is a real guest page, captured 2026-11-17 with the bot's own
User-Agent. Nothing here touches the network: every test injects a session,
and conftest blocks the transport for anything that forgets to.
"""

from datetime import date
from pathlib import Path

import pytest
import requests

from src.config import Config, load_config
from src.ingest import details
from src.models import Job
from src.reclassify import Classifiers
from src.store import Store

TODAY = date(2026, 11, 17)
PAGE = (Path(__file__).parent / "fixtures" / "details"
        / "linkedin_4437972851.html").read_text(encoding="utf-8")
ON = Config({"details": {"linkedin": {"enabled": True, "max_per_run": 3,
                                      "delay_seconds": 0}}})


class Response:
    def __init__(self, status_code=200, text=PAGE):
        self.status_code, self.text = status_code, text


class Session:
    """Answers from a script: a Response, a status code, or an exception."""

    def __init__(self, *answers):
        self.answers = list(answers) or [Response()]
        self.urls: list[str] = []
        self.headers: list[dict] = []

    def get(self, url, **kw):
        self.urls.append(url)
        self.headers.append(kw.get("headers") or {})
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return Response(answer, "") if isinstance(answer, int) else answer


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(details, "DETAILS_DIR", tmp_path / "details")
    return tmp_path / "details"


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "details.db")
    yield s
    s.close()


def job(n: int = 4437972851, **kw) -> Job:
    base = dict(
        title="Site Reliability Engineer Intern", company="TikTok",
        source="linkedin", source_ids=f"linkedin:{n}",
        url=f"https://www.linkedin.com/jobs/view/{n}",
        description="Sydney, NSW", description_is_complete=False,
        eligibility_verdict="unknown", role_level="student",
        relevance="relevant", location_bucket="sydney_metro",
        first_seen=TODAY, last_seen=TODAY,
    )
    base.update(kw)
    return Job(**base)


def run(jobs, store, session=None, config=ON, **kw):
    return details.enrich(jobs, config, store, session=session or Session(),
                          today=TODAY, sleep=lambda s: None, **kw)


# -- the parser, against the real page ---------------------------------------

def test_the_description_is_the_advertisers_text_and_nothing_else():
    text = details.parse(PAGE)
    assert len(text) > 4000
    assert text.startswith("Responsibilities")
    assert "completing or have recently completed a Bachelor" in text
    # None of LinkedIn's own page furniture: it is classifier input.
    for chrome in ("Sign in", "Show more", "Seniority level", "applicants"):
        assert chrome not in text


def test_a_page_without_the_element_parses_to_nothing():
    assert details.parse("<html><body><p>Join LinkedIn</p></body></html>") == ""
    assert details.parse("") == ""


# -- which rows are worth a request ------------------------------------------

@pytest.mark.parametrize("change", [
    dict(url="https://au.indeed.com/viewjob?jk=1", source_ids="indeed:1"),
    dict(description_is_complete=True),
    dict(role_level="professional"),
    dict(relevance="off_topic"),
    dict(eligibility_verdict="graduates_only"),
    dict(location_bucket="offshore"),
    dict(status="not_interested"),
    dict(description="Casual and part-time listing from Seek"),
])
def test_rows_that_are_not_asked_about(change):
    assert details.wanted(job(), TODAY)
    assert not details.wanted(job(**change), TODAY)


def test_an_interstate_row_is_read_because_only_the_text_can_say_they_pay():
    assert details.wanted(job(location_bucket="other_state"), TODAY)


def test_the_id_comes_from_the_url_or_the_source_ids():
    assert details.linkedin_id(job()) == "4437972851"
    assert details.linkedin_id(job(url="https://example.com",
                                   source_ids="seek:9,linkedin:77")) == "77"
    assert details.linkedin_id(job(url="", source_ids="seek:9")) is None


# -- the pass ----------------------------------------------------------------

def test_a_read_row_gets_the_full_text_and_the_complete_flag(store, cache):
    row, session = job(), Session()
    stats = run([row], store, session)
    assert session.urls == [
        "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/4437972851"]
    assert "internship-bot" in session.headers[0]["User-Agent"]
    assert row.description_is_complete and len(row.description) > 4000
    assert (stats.read, stats.fetched, stats.changed) == (1, 1, [row])
    # Cached before it was parsed, one file per listing.
    assert (cache / "linkedin" / "4437972851.html").read_text(encoding="utf-8") == PAGE


def test_off_by_default_and_then_nothing_is_requested(store):
    row, session = job(), Session()
    stats = run([row], store, session, config=Config({}))
    assert session.urls == [] and stats.candidates == 0
    assert not row.description_is_complete


def test_a_cached_page_is_never_requested_again(store):
    run([job()], store)
    again, session = job(), Session()
    stats = run([again], store, session)
    assert session.urls == []
    assert (stats.read, stats.fetched, stats.from_cache) == (1, 0, 1)


def test_a_replay_reads_the_cache_and_makes_no_requests(store):
    run([job(1)], store)
    cached, never_fetched, session = job(1), job(2), Session()
    stats = run([cached, never_fetched], store, session, replay=True)
    assert session.urls == []
    assert cached.description_is_complete
    assert not never_fetched.description_is_complete
    assert stats.read == 1


def test_the_budget_caps_requests_and_the_newest_go_first(store):
    rows = [job(n, first_seen=date(2026, 11, n)) for n in range(1, 6)]
    session = Session()
    stats = run(rows, store, session)
    assert [u.rsplit("/", 1)[1] for u in session.urls] == ["5", "4", "3"]
    assert (stats.read, stats.over_budget) == (3, 2)


@pytest.mark.parametrize("status", [429, 999, 403])
def test_the_first_refusal_ends_the_pass(store, status):
    rows = [job(n) for n in (1, 2, 3)]
    session = Session(status)
    stats = run(rows, store, session)
    assert len(session.urls) == 1
    assert stats.read == 0 and str(status) in stats.refused
    assert not any(r.description_is_complete for r in rows)


def test_a_listing_that_is_gone_is_remembered_and_not_asked_for_again(store, cache):
    stats = run([job(1)], store, Session(404))
    assert stats.gone == 1
    assert not (cache / "linkedin" / "1.html").exists()
    session = Session()
    run([job(1)], store, session)
    assert session.urls == []


def test_network_errors_keep_the_snippet_and_stop_after_a_few(store):
    rows = [job(n) for n in range(1, 6)]
    session = Session(requests.ConnectionError("down"))
    config = Config({"details": {"linkedin": {
        "enabled": True, "max_per_run": 10, "delay_seconds": 0, "max_failures": 2}}})
    stats = run(rows, store, session, config=config)
    assert len(session.urls) == 2
    assert stats.failed == 2 and "failed" in stats.refused
    assert all(r.description == "Sydney, NSW" for r in rows)


def test_a_page_with_no_description_never_claims_to_be_complete(store):
    row = job()
    stats = run([row], store, Session(Response(200, "<html>sign in</html>")))
    assert stats.unparsed == 1 and stats.read == 0
    assert not row.description_is_complete and row.description == "Sydney, NSW"


def test_the_classifiers_can_now_read_what_the_listing_requires(store, cache):
    """The point of the whole thing: a year floor is only in the full text."""
    path = cache / "linkedin" / "7.html"
    path.parent.mkdir(parents=True)
    path.write_text(
        '<div class="show-more-less-html__markup"><p>'
        + "We design and build medical devices in Brisbane. " * 6
        + "</p><ul><li>Must be an Engineering undergraduate student completing "
        "at least third year studies.</li></ul></div>", encoding="utf-8")
    row = job(7, title="Engineering Interns")
    classifiers = Classifiers.from_config(load_config())
    classifiers.apply(row)
    assert row.eligibility_verdict == "unknown"
    stats = run([row], store, replay=True)
    for changed in stats.changed:
        classifiers.apply(changed)
    assert row.eligibility_verdict == "penultimate_only"
