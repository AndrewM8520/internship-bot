"""Pay-to-intern placement brokers.

Study and Work, Premium Graduate Placements, Readygrad, Career Panacea and
Gradability do not employ interns: they sell placements, usually unpaid, to
students and recent graduates, and advertise each one as though it were a
vacancy. The titles are exactly what this project looks for ("Mechanical
Engineering Intern", Sydney), so they pass every gate and rank near the top --
on 2026-09-19 five of the thirty best-scoring surfaced listings were theirs.

DECIDED 2026-09-19: filed, not surfaced. The list lives in config.yaml
(`brokers.names`) and matching goes through the same whole-word helper as the
employer watchlist, for the same reason: `abb` must not match "abbott".
"""

from __future__ import annotations

from src.textmatch import word_present


def names(config) -> list[str]:
    if config is None:
        return []
    return [str(n).strip().lower() for n in (config.get("brokers.names", []) or []) if n]


def matches(company_norm: str, broker_names) -> str | None:
    """The configured broker name found in `company_norm`, if any."""
    company = (company_norm or "").lower()
    if not company:
        return None
    for name in broker_names:
        if word_present(name, company):
            return name
    return None
