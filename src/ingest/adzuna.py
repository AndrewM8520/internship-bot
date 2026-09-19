"""Adzuna REST client.

Two things about this API drive the whole Phase 1 design:

1. The description is a SNIPPET, not full text. Adzuna's docs: "we currently
   only provide a snipped of the job description in the response". Every Job
   produced here therefore carries description_is_complete=False, which stops
   the eligibility classifier from ever inferring `open` from silence.
2. There is NO closing/expiry date field. closing_date is set explicitly to
   None so scoring can drop the factor rather than score it as zero.

The trial quota is not officially published. Every call is counted against a
hard per-run cap, and any rate-limit headers the API returns are captured
verbatim so the real limit can be discovered rather than assumed.
"""

from __future__ import annotations

import html
import json
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import requests

from src.config import RAW_DIR, Config
from src.ingest import run_date
from src.models import Job
from src.parsers.links import clean as clean_url
from src.normalise import (
    NORM_VERSION,
    normalise_company,
    normalise_location,
    resolve_location,
    normalise_title,
)

SOURCE = "adzuna"
BASE_URL = "https://api.adzuna.com/v1/api/jobs/{country}/search/{page}"

_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

#: `app_id` / `app_key` travel as QUERY PARAMS, so requests puts them in the
#: url -- and a RequestException stringifies with that url in it ("Max retries
#: exceeded with url: /v1/api/jobs/au/search/1?app_id=...&app_key=..."). That
#: string goes into stats.errors, is printed by src/report.py and, under the
#: systemd units, is persisted to the journal. Scrubbed by name rather than by
#: value so it holds even for a credential this process never read.
_CREDENTIAL_PARAM = re.compile(r"\b(app_id|app_key)=[^&\s'\"]*", re.IGNORECASE)


def _safe_error(exc: BaseException) -> str:
    """An exception rendered for a log, with the credentials taken out.

    Same standard the url cleaning applies to Adzuna's `utm_source=<app id>`
    redirect leak: the app id is a secret wherever it turns up.
    """
    scrubbed = _CREDENTIAL_PARAM.sub(r"\1=<redacted>", str(exc))
    return f"{type(exc).__name__}: {scrubbed}"


class QuotaExceeded(RuntimeError):
    """The per-run call budget was exhausted."""


@dataclass
class FetchStats:
    calls_made: int = 0
    call_budget: int = 0
    pages_fetched: int = 0
    raw_results: int = 0
    queries_run: list[str] = field(default_factory=list)
    queries_skipped: list[str] = field(default_factory=list)
    hit_budget_cap: bool = False
    rate_limit_headers: dict[str, str] = field(default_factory=dict)
    replayed_from: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def replayed(self) -> bool:
        return self.replayed_from is not None


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    text = html.unescape(value)
    text = _TAG.sub(" ", text)
    return _WS.sub(" ", text).strip()


def _coerce_bool(value: Any) -> bool:
    """Adzuna's docs show salary_is_predicted as 0/1, but the live API has
    returned the STRING "0" -- which is truthy in Python. Getting this wrong
    ranks estimated salary as if it were stated (PLAN.md s5 warns against
    exactly that), so coerce explicitly rather than relying on truthiness.
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "none")
    return bool(value)


def _coerce_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_created(value: Any) -> date | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def parse_job(raw: dict[str, Any], today: date) -> Job | None:
    """Map one Adzuna result to a Job. Returns None if unusable."""
    native_id = str(raw.get("id") or "").strip()
    title = _clean_text(raw.get("title"))
    if not native_id or not title:
        return None

    company = _clean_text((raw.get("company") or {}).get("display_name"))
    location_obj = raw.get("location") or {}
    area = [a for a in (location_obj.get("area") or []) if a]
    # The area array parses far more reliably than display_name.
    location_for_parsing = ", ".join(area) if area else _clean_text(
        location_obj.get("display_name")
    )
    location_display = _clean_text(location_obj.get("display_name")) or location_for_parsing

    description = _clean_text(raw.get("description"))
    # Adzuna resolves a bare suburb to whichever state it guesses, and guesses
    # wrong: "Epping" for a job whose text opens "Primary Location VIC - Epping"
    # came back as Epping NSW. The listing gets the last word.
    city, state, bucket = resolve_location(
        location_for_parsing, title=title, company=company, description=description
    )

    return Job(
        source_ids=f"{SOURCE}:{native_id}",
        title=title,
        company=company,
        location=location_display,
        # Adzuna appends `utm_source=<your ADZUNA_APP_ID>` to every redirect
        # url. Stored raw, the app id ends up in jobs.db, in the Google Sheet
        # and in the digest email -- so it goes through the same cleaning the
        # email parsers use.
        url=clean_url(raw.get("redirect_url") or ""),
        source=SOURCE,
        all_sources=SOURCE,
        description=description,
        company_norm=normalise_company(company),
        title_norm=normalise_title(title),
        location_city=city,
        location_state=state,
        location_bucket=bucket,
        norm_version=NORM_VERSION,
        # Always a snippet. This is what keeps the classifier honest.
        description_is_complete=False,
        salary_min=_coerce_float(raw.get("salary_min")),
        salary_max=_coerce_float(raw.get("salary_max")),
        salary_is_estimated=_coerce_bool(raw.get("salary_is_predicted")),
        posted_date=_parse_created(raw.get("created")),
        closing_date=None,          # Adzuna provides none. Explicit, not absent.
        first_seen=today,
        last_seen=today,
    )


def _run_dir(run_id: str) -> Path:
    return RAW_DIR / run_id


def newest_cached_run() -> str | None:
    if not RAW_DIR.exists():
        return None
    runs = sorted(p.name for p in RAW_DIR.iterdir() if p.is_dir())
    return runs[-1] if runs else None


def fetch(
    config: Config,
    *,
    replay: bool = False,
    session: requests.Session | None = None,
) -> tuple[list[Job], FetchStats]:
    """Fetch (or replay) all configured queries.

    replay=True reads the newest cached run from data/raw/ and makes zero API
    calls, which is what makes iterating on the classifier and dedup free.
    """
    # LOCAL date, not UTC. Every user-facing date in this system is local:
    # "closes in 3 days", the Saturday 09:00 digest, the `since` watermark
    # written by run_digest.py. Sydney is UTC+10, so between midnight and
    # 10am local the UTC date is still yesterday -- and the ingest timer
    # fires at 07:30, squarely inside that window. Stamping first_seen in UTC
    # there dates every listing a day early and makes it look older than it
    # is to the digest's "new since" comparison.
    today = date.today()
    budget = int(config.get("adzuna.max_calls_per_run", 20))
    stats = FetchStats(call_budget=budget)

    if replay:
        return _replay(today, stats)

    country = config.get("adzuna.country", "au")
    per_page = int(config.get("adzuna.results_per_page", 50))
    max_days_old = config.get("adzuna.max_days_old")
    timeout = int(config.get("adzuna.timeout_seconds", 20))
    queries = config.get("adzuna.queries", []) or []

    app_id = Config.secret("ADZUNA_APP_ID")
    app_key = Config.secret("ADZUNA_APP_KEY")

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = _run_dir(run_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    stats.replayed_from = None

    sess = session or requests.Session()
    jobs: list[Job] = []

    for query in queries:
        name = query.get("name", "unnamed")
        if stats.calls_made >= budget:
            stats.hit_budget_cap = True
            stats.queries_skipped.append(name)
            continue
        stats.queries_run.append(name)

        for page in range(1, int(query.get("max_pages", 1)) + 1):
            if stats.calls_made >= budget:
                stats.hit_budget_cap = True
                break

            params: dict[str, Any] = {
                "app_id": app_id,
                "app_key": app_key,
                "results_per_page": per_page,
                "content-type": "application/json",
            }
            if max_days_old:
                params["max_days_old"] = max_days_old
            params.update(query.get("params", {}))

            url = BASE_URL.format(country=country, page=page)
            stats.calls_made += 1
            try:
                resp = sess.get(url, params=params, timeout=timeout)
            except requests.RequestException as exc:
                stats.errors.append(f"{name} p{page}: {_safe_error(exc)}")
                break

            for header, value in resp.headers.items():
                if "ratelimit" in header.lower() or "x-rate" in header.lower():
                    stats.rate_limit_headers[header] = value

            if resp.status_code != 200:
                stats.errors.append(
                    f"{name} p{page}: HTTP {resp.status_code} {resp.text[:200]}"
                )
                break

            try:
                payload = resp.json()
            except ValueError as exc:
                stats.errors.append(f"{name} p{page}: bad JSON ({exc})")
                break

            # Cache BEFORE parsing, so a parser bug never costs quota twice.
            cache_path = out_dir / f"{name}-p{page}.json"
            cache_path.write_text(json.dumps(payload, indent=1), encoding="utf-8")

            results = payload.get("results") or []
            stats.pages_fetched += 1
            stats.raw_results += len(results)
            jobs.extend(j for j in (parse_job(r, today) for r in results) if j)

            if len(results) < per_page:
                break       # last page for this query; don't burn a call proving it
            time.sleep(0.3)  # be polite

    return jobs, stats


def _replay(today: date, stats: FetchStats) -> tuple[list[Job], FetchStats]:
    run_id = newest_cached_run()
    if run_id is None:
        stats.errors.append("--replay requested but data/raw/ has no cached runs")
        return [], stats

    stats.replayed_from = run_id
    today = run_date(run_id, today)       # when it was seen, not when replayed
    jobs: list[Job] = []
    for path in sorted(_run_dir(run_id).glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            stats.errors.append(f"{path.name}: {exc}")
            continue
        results = payload.get("results") or []
        stats.pages_fetched += 1
        stats.raw_results += len(results)
        stats.queries_run.append(path.stem)
        jobs.extend(j for j in (parse_job(r, today) for r in results) if j)
    return jobs, stats
