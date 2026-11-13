"""Fetchers. Each returns `list[Job]` plus a stats dataclass, and caches every
raw response to a timestamped run directory before parsing it."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

RUN_ID_FORMAT = "%Y%m%dT%H%M%SZ"
_LOCAL = ZoneInfo("Australia/Sydney")


def new_run_id() -> str:
    """The name of this run's cache directory: a UTC timestamp, so run ids
    sort in the order they were fetched."""
    return datetime.now(UTC).strftime(RUN_ID_FORMAT)


def newest_run(cache_dir: Path) -> str | None:
    """The newest run id cached under `cache_dir`, which is what a replay
    re-parses. None when nothing has ever been cached there."""
    if not cache_dir.exists():
        return None
    runs = sorted(p.name for p in cache_dir.iterdir() if p.is_dir())
    return runs[-1] if runs else None


def run_date(run_id: str | None, fallback: date) -> date:
    """The local date a cached run was FETCHED on.

    A replay re-parses what a past run saw, so that is when the listings in it
    were seen -- not today. Stamping today made a replay indistinguishable
    from a fresh sighting, which was harmless until listings started aging on
    `last_seen` (2026-09-19): from then on, replaying a month-old cache
    against the real store would have reset the age of every row in it and
    silenced the digest's staleness warning.

    Run ids are UTC; every date in this system is Sydney-local (see
    adzuna.fetch), hence the conversion rather than a slice of the string.
    """
    try:
        stamp = datetime.strptime(run_id or "", RUN_ID_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return fallback
    return stamp.astimezone(_LOCAL).date()
