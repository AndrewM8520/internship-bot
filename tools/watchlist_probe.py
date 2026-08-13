#!/usr/bin/env python3
"""Measure what each careers page actually supports, before trusting it.

    ./venv/bin/python tools/watchlist_probe.py --all
    ./venv/bin/python tools/watchlist_probe.py --url https://... --name cochlear
    ./venv/bin/python tools/watchlist_probe.py --all --stability

This is the same rule the README applies to Glassdoor -- *test it before
building it*. Two questions decide whether an employer is worth checking, and
neither can be answered by looking at the URL:

  1. Can anything be EXTRACTED? A known ATS or JSON-LD gives real listings with
     full descriptions. Most careers pages give neither.
  2. Does the hash SIT STILL? A page that rebuilds its markup on every request
     reports "changed" every single run. That is worse than not checking it,
     because a section that always fires is a section you learn to skip.

--stability answers (2) by fetching twice, thirty seconds apart, and comparing.
It is off by default because it doubles the request count.

Read-only: writes nothing to the database and nothing to data/. Output is the
`mode:` line to paste into config.yaml under each employer.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests

from src.config import load_config
from src.ingest.watchlist import USER_AGENT, RobotsCache
from src.parsers import jobposting
from src.watchlist import Employer, employers

GREEN, YELLOW, RED, DIM, BOLD, RESET = (
    "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"
)


def _c(text, colour):
    return f"{colour}{text}{RESET}" if sys.stdout.isatty() else str(text)


def _get(session, url, *, method="GET", json_body=None, params=None, timeout=20):
    headers = {"User-Agent": USER_AGENT,
               "Accept": "application/json" if json_body is not None else "*/*"}
    resp = session.request(method, url, headers=headers, json=json_body,
                           params=params, timeout=timeout)
    return resp


def probe(employer: Employer, session, *, stability: bool, timeout: int) -> dict:
    """Everything worth knowing about one careers URL."""
    out = {
        "name": employer.name,
        "url": employer.careers_url,
        "ats": jobposting.detect_ats(employer.careers_url) or "-",
        "robots": "?",
        "http": "",
        "api": 0,
        "jsonld": 0,
        "described": 0,
        "titles": [],
        "hash": "",
        "stable": None,
        "mode": "skip",
        "note": "",
    }
    robots = RobotsCache(session, timeout)
    allowed = robots.allowed(employer.careers_url)
    out["robots"] = "allow" if allowed else "DENY"
    if not allowed:
        out["note"] = "robots.txt disallows this path"
        return out

    # 1. ATS API
    plan = jobposting.api_plan(employer.careers_url)
    if plan is not None:
        try:
            resp = _get(session, plan.url, method=plan.method,
                        json_body=plan.json_body, params=plan.params or None,
                        timeout=timeout)
            out["http"] = str(resp.status_code)
            if resp.status_code == 200:
                jobs, refs = jobposting.parse_listing_payload(
                    plan, resp.json(), employer.name, date.today(), employer.slug
                )
                out["api"] = len(jobs)
                out["described"] = sum(1 for j in jobs if j.description_is_complete)
                out["titles"] = [j.title for j in jobs[:3]]
                if jobs:
                    out["mode"] = "api"
                    out["note"] = (
                        f"{plan.family}; {len(refs)} need a detail call"
                        if refs else f"{plan.family}; descriptions in the list call"
                    )
        except (requests.RequestException, ValueError) as exc:
            out["note"] = f"api: {type(exc).__name__}"

    # 2. The page itself -- for JSON-LD and for the hash
    html = ""
    try:
        resp = _get(session, employer.careers_url, timeout=timeout)
        out["http"] = out["http"] or str(resp.status_code)
        if resp.status_code == 200:
            html = resp.text
    except requests.RequestException as exc:
        out["note"] = out["note"] or f"page: {type(exc).__name__}"
        return out

    if html:
        out["hash"] = jobposting.content_hash(html)[:12]
        ld = jobposting.parse_jsonld(
            html, employer.name, employer.careers_url, date.today(), employer.slug
        )
        out["jsonld"] = len(ld)
        if not out["api"] and ld:
            out["mode"] = "jsonld"
            out["described"] = sum(1 for j in ld if j.description_is_complete)
            out["titles"] = [j.title for j in ld[:3]]
            out["note"] = out["note"] or "schema.org/JobPosting in the page"
        elif not out["api"]:
            out["mode"] = "hash"
            out["note"] = out["note"] or "no listings extractable; hash only"

    # 3. Hash stability -- the question that decides whether `hash` is usable
    if stability and html:
        time.sleep(30)
        try:
            again = _get(session, employer.careers_url, timeout=timeout)
            if again.status_code == 200:
                out["stable"] = (
                    jobposting.content_hash(again.text) == jobposting.content_hash(html)
                )
                if out["stable"] is False and out["mode"] == "hash":
                    out["mode"] = "skip"
                    out["note"] = "hash flaps between identical requests"
        except requests.RequestException:
            pass

    return out


def render(results: list[dict]) -> None:
    print()
    print(_c(f"  {'employer':<22}{'ats':<16}{'api':>5}{'ld':>5}{'full':>6}"
             f"{'stable':>8}  mode", BOLD))
    print(f"  {'-' * 74}")
    for r in results:
        stable = {True: _c("yes", GREEN), False: _c("NO", RED), None: _c("-", DIM)}[
            r["stable"]
        ]
        mode_colour = {"api": GREEN, "jsonld": GREEN, "hash": YELLOW, "skip": RED}
        print(f"  {r['name'][:21]:<22}{r['ats'][:15]:<16}"
              f"{r['api']:>5}{r['jsonld']:>5}{r['described']:>6}{stable:>8}  "
              f"{_c(r['mode'], mode_colour.get(r['mode'], DIM))}")
        if r["note"]:
            print(f"    {_c(r['note'], DIM)}")
        for title in r["titles"]:
            print(f"      {_c('- ' + title[:64], DIM)}")

    usable = [r for r in results if r["mode"] in ("api", "jsonld")]
    described = sum(r["described"] for r in results)
    needs_detail = [r for r in results if "detail call" in r["note"]]
    print()
    print(f"  {len(usable)}/{len(results)} employers yield listings; "
          f"{described} with a full description in the list call.")
    if needs_detail:
        # Otherwise a column of zeroes reads as a failure when it is not one.
        print(_c(f"  {len(needs_detail)} of them (Workday/SmartRecruiters) return "
                 f"descriptions only from a\n  per-listing detail call, which the "
                 f"probe does not make. `full` is 0 here by\n  design; the real run "
                 f"fetches them, capped and student-titled first.", DIM))
    print(_c("  Paste `mode:` into config.yaml under each employer.", DIM))
    print()
    print(_c("  config.yaml block:", BOLD))
    for r in results:
        print(f"      - name: {r['name']}")
        print(f"        careers_url: {r['url']}")
        print(f"        mode: {r['mode']}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--all", action="store_true",
                   help="probe every watchlist employer that has a careers_url")
    p.add_argument("--url", help="probe one URL not yet in config.yaml")
    p.add_argument("--name", default="probe", help="employer name for --url")
    p.add_argument("--stability", action="store_true",
                   help="fetch each page twice, 30s apart, and compare hashes")
    p.add_argument("--timeout", type=int, default=20)
    args = p.parse_args(argv)

    if args.url:
        targets = [Employer(name=args.name.lower(), careers_url=args.url)]
    elif args.all:
        config = load_config()
        targets = [e for e in employers(config) if e.careers_url]
        if not targets:
            print("No watchlist employer has a careers_url yet. Add one, or use "
                  "--url to probe a candidate first.", file=sys.stderr)
            return 1
    else:
        p.print_help()
        return 1

    session = requests.Session()
    results = []
    for employer in targets:
        print(f"  probing {employer.name} ...", file=sys.stderr)
        results.append(probe(employer, session, stability=args.stability,
                             timeout=args.timeout))
        time.sleep(1.0)
    render(results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
