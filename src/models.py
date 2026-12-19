"""The Job record.

Two invariants encoded here, both from docs/plan.md s7:

1. `id` is a SURROGATE key assigned on first sight. It is never derived from
   content. A content hash would change every time normalisation improves,
   forking rows and orphaning the hand-typed columns below.
2. `status`, `applied_date`, `notes` and `status_date` are USER-OWNED.
   Nothing in the pipeline may ever write them; see store.USER_COLUMNS and
   store.COMPUTED_COLUMNS.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, fields
from datetime import date
from typing import Any

Verdict = str  # open|soft_penultimate|penultimate_only|final_year|graduates_only|unknown
Confidence = str  # high|medium|low

VERDICTS = (
    "open",
    "soft_penultimate",
    "penultimate_only",
    "final_year",
    "graduates_only",
    "unknown",
)

#: Verdicts that are surfaced to the user rather than filed away for 2028.
SURFACED_VERDICTS = ("open", "soft_penultimate", "unknown")


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Job:
    # --- identity -----------------------------------------------------------
    id: str = field(default_factory=new_id)
    source_ids: str = ""              # comma-separated "source:native_id"

    # --- as displayed -------------------------------------------------------
    title: str = ""
    company: str = ""
    location: str = ""
    url: str = ""
    source: str = ""                  # where it was FIRST seen
    all_sources: str = ""             # comma-separated, shows cross-posting
    description: str = ""

    # --- normalised, stored as real columns so matching can evolve ----------
    company_norm: str = ""
    title_norm: str = ""
    location_city: str = ""
    location_state: str = ""
    location_bucket: str = "unknown"
    norm_version: int = 0

    # --- eligibility --------------------------------------------------------
    eligibility_verdict: Verdict = "unknown"
    eligibility_confidence: Confidence = "low"
    eligibility_evidence: str = ""
    description_is_complete: bool = False

    # --- role level: is this a student role at all? See src/rolelevel.py. ----
    role_level: str = "unclear"
    role_level_evidence: str = ""

    # --- relevance: is this in my field at all? See src/relevance.py. ------
    relevance: str = "unclear"
    relevance_evidence: str = ""

    # Fourth question, and only for roles outside commuting range: does the ad
    # say it pays to get me there? See src/relocation.py.
    relocation_support: str = "unclear"
    relocation_evidence: str = ""

    # --- other computed -----------------------------------------------------
    citizenship_required: bool = False        # informational; weight 0
    salary_min: float | None = None
    salary_max: float | None = None
    salary_is_estimated: bool = False
    #: "" | "year" | "hour". What the stated figure is PER -- Prosple writes
    #: both "AUD 66,000 / Year" and "AUD 38 / hourly", and without this an
    #: hourly rate is indistinguishable from an absurdly low annual salary.
    #: src/score.py drops the salary factor entirely when this is "hour"
    #: rather than ranking 38 against 100,000.
    salary_period: str = ""
    posted_date: date | None = None
    closing_date: date | None = None          # always None from Adzuna
    first_seen: date | None = None
    last_seen: date | None = None
    score: float = 0.0
    score_reason: str = ""
    #: The day the CURRENT round of this listing was first seen, when it is
    #: not the round the row was created for: the employer opened the same
    #: position again (src/dedupe.py:starts_new_round). None for a listing
    #: still on its first round. Computed by the pipeline; what I said about
    #: a round is compared against it in src/surfacing.py.
    round_started: date | None = None

    # --- user-owned. NEVER written by the pipeline. -------------------------
    status: str = "new"
    applied_date: date | None = None
    notes: str = ""
    #: The day I last SAID the status (the mark's sent date, or the day a
    #: sheet edit was read). What `not_yet` is timed from: see
    #: src/surfacing.py:is_held.
    status_date: date | None = None

    def to_row(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):
            value = getattr(self, f.name)
            if isinstance(value, date):
                value = value.isoformat()
            elif isinstance(value, bool):
                value = int(value)
            out[f.name] = value
        return out

    @property
    def source_id_set(self) -> set[str]:
        return {s for s in self.source_ids.split(",") if s}

    @property
    def all_source_set(self) -> set[str]:
        return {s for s in self.all_sources.split(",") if s}
