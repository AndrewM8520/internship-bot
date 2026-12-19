"""Quota accounting and caching in the fetch loop.

The trial limit is not officially published, so the hard per-run cap is the
only thing standing between a config typo and a burnt month of quota.
"""

import json

import pytest
import requests

from src.config import Config
from src.ingest import adzuna


class FakeResponse:
    def __init__(self, results, status_code=200, headers=None):
        self._payload = {"count": len(results), "results": results}
        self.status_code = status_code
        self.headers = headers or {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


class FakeSession:
    """Returns a full page every time, so paging never terminates naturally."""

    def __init__(self, results_per_page=50, status_code=200, headers=None, raise_on=None):
        self.calls = []
        self.results_per_page = results_per_page
        self.status_code = status_code
        self.headers = headers or {}
        self.raise_on = raise_on

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params))
        if self.raise_on is not None and len(self.calls) >= self.raise_on:
            raise requests.RequestException("boom")
        results = [
            {
                "id": f"{len(self.calls)}-{i}",
                "title": "Engineering Intern",
                "company": {"display_name": "Testco"},
                "location": {"area": ["Australia", "New South Wales", "Sydney"]},
                "description": "snippet…",
                "created": "2026-08-07T00:00:00Z",
                "redirect_url": "https://example.test/x",
                "salary_is_predicted": "0",
            }
            for i in range(self.results_per_page)
        ]
        return FakeResponse(results, self.status_code, self.headers)


def cfg(**overrides):
    base = {
        "adzuna": {
            "country": "au",
            "results_per_page": 5,
            "max_days_old": 7,
            "max_calls_per_run": 3,
            "timeout_seconds": 5,
            "queries": [
                {"name": "q1", "params": {"what": "a"}, "max_pages": 3},
                {"name": "q2", "params": {"what": "b"}, "max_pages": 3},
                {"name": "q3", "params": {"what": "c"}, "max_pages": 3},
            ],
        }
    }
    base["adzuna"].update(overrides)
    return Config(base)


@pytest.fixture(autouse=True)
def _env_and_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("ADZUNA_APP_ID", "test-id")
    monkeypatch.setenv("ADZUNA_APP_KEY", "test-key")
    monkeypatch.setattr(adzuna, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(adzuna.time, "sleep", lambda _s: None)


def test_call_budget_is_a_hard_stop():
    session = FakeSession(results_per_page=5)
    _jobs, stats = adzuna.fetch(cfg(), session=session)
    assert stats.calls_made == 3
    assert len(session.calls) == 3
    assert stats.hit_budget_cap is True
    assert stats.queries_skipped, "queries beyond the budget should be reported"


def test_budget_of_zero_makes_no_calls():
    session = FakeSession()
    _jobs, stats = adzuna.fetch(cfg(max_calls_per_run=0), session=session)
    assert session.calls == []
    assert stats.calls_made == 0


def test_paging_stops_early_on_a_short_page():
    """A page shorter than results_per_page is the last one -- don't burn a
    call proving it.
    """
    session = FakeSession(results_per_page=2)   # config asks for 5
    _jobs, stats = adzuna.fetch(cfg(max_calls_per_run=20), session=session)
    assert stats.calls_made == 3, "one call per query, no second pages"
    assert stats.pages_fetched == 3


def test_max_days_old_is_sent():
    session = FakeSession(results_per_page=1)
    adzuna.fetch(cfg(), session=session)
    _url, params = session.calls[0]
    assert params["max_days_old"] == 7
    assert params["results_per_page"] == 5
    assert params["app_id"] == "test-id"


def test_raw_responses_are_cached_before_parsing(tmp_path):
    session = FakeSession(results_per_page=1)
    adzuna.fetch(cfg(max_calls_per_run=2), session=session)
    runs = list((tmp_path / "raw").iterdir())
    assert len(runs) == 1
    cached = sorted(p.name for p in runs[0].iterdir())
    assert cached == ["q1-p1.json", "q2-p1.json"]
    payload = json.loads((runs[0] / "q1-p1.json").read_text())
    assert payload["results"]


def test_rate_limit_headers_are_captured_verbatim():
    session = FakeSession(
        results_per_page=1,
        headers={"X-RateLimit-Remaining": "873", "Content-Type": "application/json"},
    )
    _jobs, stats = adzuna.fetch(cfg(max_calls_per_run=1), session=session)
    assert stats.rate_limit_headers == {"X-RateLimit-Remaining": "873"}


def test_http_error_is_recorded_and_does_not_abort_the_run():
    session = FakeSession(results_per_page=1, status_code=429)
    jobs, stats = adzuna.fetch(cfg(max_calls_per_run=3), session=session)
    assert jobs == []
    assert len(stats.errors) == 3
    assert "429" in stats.errors[0]


def test_network_error_is_recorded_and_does_not_abort_the_run():
    session = FakeSession(results_per_page=1, raise_on=2)
    jobs, stats = adzuna.fetch(cfg(max_calls_per_run=3), session=session)
    assert len(jobs) == 1, "the first query's results should survive"
    assert stats.errors


class TestCredentialsStayOutOfTheLog:
    """`app_id` / `app_key` travel as query params, so requests puts them in
    the url -- and a RequestException stringifies WITH that url. That string
    goes into stats.errors, is printed by src/report.py, and under the systemd
    units is persisted to the journal. Same standard the url cleaning already
    applies to Adzuna's `utm_source=<app id>` redirect leak."""

    MESSAGE = (
        "HTTPSConnectionPool(host='api.adzuna.com', port=443): Max retries "
        "exceeded with url: /v1/api/jobs/au/search/1?app_id=ab12cd34&"
        "app_key=deadbeefcafe1234 (Caused by ConnectTimeoutError())"
    )

    class LeakySession:
        def __init__(self, message):
            self.message = message
            self.calls = []

        def get(self, url, params=None, timeout=None):
            self.calls.append((url, params))
            raise requests.ConnectionError(self.message)

    def test_the_recorded_error_carries_neither_credential(self):
        session = self.LeakySession(self.MESSAGE)
        _jobs, stats = adzuna.fetch(cfg(max_calls_per_run=3), session=session)
        assert stats.errors
        for error in stats.errors:
            assert "ab12cd34" not in error
            assert "deadbeefcafe1234" not in error

    def test_it_still_says_what_went_wrong_and_where(self):
        session = self.LeakySession(self.MESSAGE)
        _jobs, stats = adzuna.fetch(cfg(max_calls_per_run=1), session=session)
        assert "ConnectionError" in stats.errors[0]
        assert "api.adzuna.com" in stats.errors[0]
        assert "q1 p1" in stats.errors[0]

    def test_scrubbing_is_by_param_name_not_by_known_value(self):
        """So it holds for a credential this process never read -- a proxy's
        own key, a redirect, a value that changed since startup."""
        scrubbed = adzuna._safe_error(requests.RequestException(self.MESSAGE))
        assert "app_id=<redacted>" in scrubbed
        assert "app_key=<redacted>" in scrubbed


def test_replay_makes_no_calls_and_reports_its_source(tmp_path):
    session = FakeSession(results_per_page=1)
    adzuna.fetch(cfg(max_calls_per_run=2), session=session)
    before = len(session.calls)

    jobs, stats = adzuna.fetch(cfg(), replay=True)
    assert len(session.calls) == before
    assert stats.calls_made == 0
    assert stats.replayed is True
    assert stats.replayed_from
    assert jobs


def test_replay_with_no_cache_is_an_error_not_a_crash():
    _jobs, stats = adzuna.fetch(cfg(), replay=True)
    assert stats.errors
    assert "no cached runs" in stats.errors[0]


class FlakySession(FakeSession):
    """Answers 503 for the calls numbered in `fail`, 200 otherwise."""

    def __init__(self, fail, **kw):
        super().__init__(**kw)
        self.fail = set(fail)

    def get(self, url, params=None, timeout=None):
        resp = super().get(url, params=params, timeout=timeout)
        if len(self.calls) in self.fail:
            resp.status_code = 503
            resp.text = "<html>Uh oh, something isn't right</html>"
        return resp


def test_a_503_is_asked_again_and_the_page_is_kept():
    session = FlakySession(fail={1}, results_per_page=1)
    jobs, stats = adzuna.fetch(cfg(max_calls_per_run=3), session=session)
    assert stats.errors == []
    assert stats.retries == 1
    assert len(jobs) == 3
    # The repeat is not charged to the call budget.
    assert stats.calls_made == 3 and len(session.calls) == 4


def test_retries_stop_at_their_per_page_limit():
    session = FlakySession(fail={1, 2, 3}, results_per_page=1)
    _jobs, stats = adzuna.fetch(cfg(max_calls_per_run=1, retries=2), session=session)
    assert stats.retries == 2
    assert len(stats.errors) == 1 and "HTTP 503" in stats.errors[0]


def test_an_outage_cannot_spend_more_than_the_run_retry_budget():
    session = FlakySession(fail=set(range(1, 100)), results_per_page=1)
    _jobs, stats = adzuna.fetch(
        cfg(max_calls_per_run=3, retries=2, max_retries_per_run=3), session=session)
    assert stats.retries == 3
    assert len(session.calls) == 3 + 3


def test_a_4xx_is_never_retried():
    session = FakeSession(status_code=401)
    _jobs, stats = adzuna.fetch(cfg(max_calls_per_run=1), session=session)
    assert stats.retries == 0 and len(session.calls) == 1
