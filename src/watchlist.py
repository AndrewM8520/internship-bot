"""The employer watchlist, read once and shared by everything that needs it.

docs/plan.md s6's list of ~19 employers is consumed by three unrelated things, and
before Phase 9 two of them read config.yaml directly and independently:

  * src/score.py    -- a flat scoring bonus for a watchlist employer
  * src/relevance.py -- a watchlist employer is engineering-relevant by
                        definition, whatever its ad says
  * src/ingest/watchlist.py (Phase 9) -- actually fetches their careers pages

Three readers of one list is three chances for it to drift, so they all come
through here instead.

Phase 9 needs a URL per employer, which the original bare-string form has
nowhere to put. Rather than reshape the config under the two existing readers,
a tier entry may now be EITHER form:

    tier1:
      - cochlear                            # still valid, still means the same
      - name: resmed
        careers_url: https://...
        mode: api

An entry with no `careers_url` is scored and treated as relevant exactly as
before; it simply is not fetched. That is what lets the list be filled in one
employer at a time instead of all at once.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.textmatch import word_present

#: Fetch strategy. Set per employer by tools/watchlist_probe.py, which measures
#: what each page actually supports rather than guessing.
#:
#:   auto   -- try `api`, fall back to `jsonld`, fall back to `hash`
#:   api    -- the host is a known ATS with a public JSON endpoint
#:   jsonld -- the page carries schema.org/JobPosting blocks
#:   hash   -- no extraction; report "something changed at Cochlear, go look"
#:   skip   -- do not fetch at all (JS-only page, or an unstable hash)
MODES = ("auto", "api", "jsonld", "hash", "skip")
DEFAULT_MODE = "auto"

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    """A filesystem- and primary-key-safe form of an employer name.

    Used for data/watchlist/<run>/<slug>.json and for the watchlist_state
    primary key, so it has to stay stable: renaming an employer in config.yaml
    orphans its stored hash and costs one spurious "changed" report.
    """
    return _SLUG_STRIP.sub("-", (name or "").strip().lower()).strip("-")


@dataclass(frozen=True)
class Employer:
    name: str                       # lower-case, as matched against company_norm
    tier: str = ""                  # tier1 / tier2 / tier3, for reporting only
    careers_url: str = ""
    mode: str = DEFAULT_MODE

    @property
    def slug(self) -> str:
        return slugify(self.name)

    @property
    def fetchable(self) -> bool:
        return bool(self.careers_url) and self.mode != "skip"


def _coerce(entry, tier: str) -> Employer | None:
    """One tier entry -> an Employer. Accepts the string and mapping forms."""
    if isinstance(entry, str):
        name = entry.strip().lower()
        return Employer(name=name, tier=tier) if name else None
    if isinstance(entry, dict):
        name = str(entry.get("name", "")).strip().lower()
        if not name:
            return None
        mode = str(entry.get("mode", DEFAULT_MODE)).strip().lower()
        if mode not in MODES:
            # A typo here would silently disable an employer, which is exactly
            # the kind of quiet failure the `empty` column exists to catch
            # elsewhere. Fall back to auto rather than to skip.
            mode = DEFAULT_MODE
        return Employer(
            name=name,
            tier=tier,
            careers_url=str(entry.get("careers_url", "")).strip(),
            mode=mode,
        )
    return None


def employers(config) -> list[Employer]:
    """Every watchlist employer, in config order, both entry forms flattened."""
    out: list[Employer] = []
    seen: set[str] = set()
    for tier, entries in (config.get("watchlist", {}) or {}).items():
        for entry in entries or []:
            employer = _coerce(entry, str(tier))
            if employer is None or employer.name in seen:
                continue
            seen.add(employer.name)
            out.append(employer)
    return out


def names(config) -> list[str]:
    """Just the employer names, lower-cased.

    This is the shape src/score.py and src/relevance.py want, and returning it
    from here is what stops those two from parsing config.yaml themselves.
    """
    return [e.name for e in employers(config)]


def matches(company_norm: str, employer_names) -> str | None:
    """Which watchlist employer this company is, or None.

    Sharing the LIST was not enough. score.py matched on word boundaries and
    relevance.py on raw substring containment, so with `abb` on the list
    "abbott" (a real AU medical-device employer) classified WATCHLIST --
    relevant by definition, gate bypassed -- while scoring no watchlist bonus,
    because the other reader disagreed. Both now ask here.

    Whole-word, so "abb" does not match "abbott" or "cabbage"; the equality
    case is kept for a name whose own punctuation would fight the boundary.
    """
    if not company_norm:
        return None
    for name in employer_names or ():
        if not name:
            continue
        if company_norm == name or word_present(name, company_norm):
            return name
    return None


def fetchable(config) -> list[Employer]:
    """The employers Phase 9 will actually go out to the network for."""
    return [e for e in employers(config) if e.fetchable]
