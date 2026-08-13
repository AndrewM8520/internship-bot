"""Does this listing say it will pay to get him there?

A fourth question, independent of the other three, and it only matters for one
kind of listing. Sydney is commutable, so a Sydney role never needs an answer.
Everywhere else does: 551 of 731 stored rows are outside commuting range, and
an unpaid interstate internship is not an opportunity, it is a bill. PLAN.md
s12 records "interstate relocation: yes" -- that was about willingness, and
willingness is not the same as affordability.

So the question here is narrow and factual: does the ad STATE that it provides
flights, accommodation, a living-away allowance, or relocation assistance?

  provided -- it says so, and the phrase is kept as evidence
  refused  -- it says the opposite ("relocation is not provided", "at your own
              expense"). Rare, and worth separating from silence.
  unclear  -- it says nothing

`unclear` is the overwhelmingly common answer and it is NOT the same as
`refused`. Only 14 of 731 stored rows mention relocation at all, and not one
of those had a complete description -- they are snippet matches. So silence
here means the text ran out, not that the employer will not pay.

That distinction is why the scoring penalty for silence lives in src/score.py
and is deliberately a multiplier rather than a filter: a silent interstate
role sinks, it does not vanish. It stays in the sheet, and one line in its
score_reason says why it sank, so the ranking can be argued with.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PROVIDED = "provided"
REFUSED = "refused"
UNCLEAR = "unclear"

LEVELS = (PROVIDED, REFUSED, UNCLEAR)

#: Word boundaries are not decoration here. A first pass without them matched
#: "housing" inside "Automated Warehousing" and "camp" inside "campaign", and
#: a false `provided` is worse than a miss: it promotes a role he cannot
#: actually afford to take, which is the exact error this module exists to
#: prevent.
_DEFAULT_SIGNALS = [
    r"relocation (?:assistance|support|allowance|package|benefits?|paid|provided)",
    r"assistance with relocation",
    r"we (?:will )?(?:cover|pay for|provide) (?:your )?relocation",
    r"\baccommodation (?:is )?(?:provided|included|paid|covered|supplied|arranged)",
    r"(?:provided|subsidised|subsidized|free|paid)\s+accommodation",
    r"\bhousing (?:is )?(?:provided|included|paid|covered|subsidised|subsidized)",
    r"(?:provided|subsidised|subsidized|free|paid)\s+housing",
    r"\bflights? (?:are )?(?:provided|included|paid|covered)",
    r"(?:paid|covered|provided)\s+flights?",
    r"fly[- ]?in[- ]?fly[- ]?out",
    r"\bfifo\b",
    r"\bdido\b",
    r"drive[- ]?in[- ]?drive[- ]?out",
    r"living[- ]away[- ]from[- ]home allowance",
    r"\blafha\b",
    r"camp accommodation",
    r"\bmess and quarters\b",
    r"travel and accommodation (?:are )?(?:provided|included|paid|covered)",
    r"(?:site|remote area) allowance",
    r"visa sponsorship",
    r"(?:we )?sponsor(?:ship)? (?:your )?visa",
]

#: Phrases that mean the opposite. Checked FIRST, because they contain the
#: positive words: "relocation assistance is not provided" matches a signal.
_DEFAULT_NEGATORS = [
    r"no relocation",
    r"relocation (?:assistance |support |costs? )?(?:is |are |will )?not\b",
    r"(?:not|non)[- ]negotiable relocation",
    r"without relocation",
    r"at (?:your|the candidate'?s) own (?:expense|cost)",
    r"must (?:arrange|fund|cover|provide) (?:your|their) own accommodation",
    r"(?:unable|not able) to (?:offer|provide|support)\s+(?:\w+\s+){0,2}"
    r"(?:relocation|accommodation|housing|sponsorship|visas?)",
    r"(?:no|not offering) visa sponsorship",
    r"candidates must (?:already )?(?:be located|reside)",
]

#: Buckets he can reach from home. Everything else has to pay its own way.
COMMUTABLE = ("sydney_metro", "nsw_regional")


def needs_relocation(location_bucket: str) -> bool:
    """Whether relocation support is even a relevant question for this row."""
    return (location_bucket or "unknown") not in COMMUTABLE


@dataclass
class RelocationResult:
    level: str = UNCLEAR
    evidence: str = ""


class RelocationClassifier:
    def __init__(self, config=None):
        signals = list(_DEFAULT_SIGNALS)
        negators = list(_DEFAULT_NEGATORS)
        if config is not None:
            signals.extend(str(p) for p in (config.get("relocation.signals") or []))
            negators.extend(str(p) for p in (config.get("relocation.negators") or []))
        self.signals = [re.compile(p, re.IGNORECASE) for p in signals]
        self.negators = [re.compile(p, re.IGNORECASE) for p in negators]

    @staticmethod
    def _first(patterns, text: str) -> str | None:
        for pattern in patterns:
            found = pattern.search(text)
            if found:
                return found.group(0)
        return None

    def classify(self, title: str, description: str = "") -> RelocationResult:
        text = f"{title or ''} {description or ''}".strip()
        if not text:
            return RelocationResult(UNCLEAR, "no text to read")

        # Negators first: they contain the positive words by construction.
        refused = self._first(self.negators, text)
        if refused:
            return RelocationResult(REFUSED, f'"{refused}"')

        hit = self._first(self.signals, text)
        if hit:
            return RelocationResult(PROVIDED, f'"{hit}"')

        return RelocationResult(UNCLEAR, "no relocation or accommodation terms stated")


def classify_job(job, classifier: RelocationClassifier) -> RelocationResult:
    return classifier.classify(job.title, job.description)
