"""Does this listing say it will pay to get him there?

A fourth question, independent of the other three, and it only matters for one
kind of listing. Sydney is commutable, so a Sydney role never needs an answer.
Everywhere else does: 659 of 876 stored rows are outside commuting range
(measured 2026-08-14), and an unpaid interstate internship is not an
opportunity, it is a bill. PLAN.md s12 records "interstate relocation: yes" --
that was about willingness, and willingness is not the same as affordability.

So the question here is narrow and factual: does the ad STATE that it provides
flights, accommodation, a living-away allowance, or relocation assistance?

  provided -- it says so, and the phrase is kept as evidence
  refused  -- it says the opposite ("relocation is not provided", "at your own
              expense"). Rare, and worth separating from silence.
  unclear  -- it says nothing

`unclear` is the overwhelmingly common answer and it is NOT the same as
`refused`. Only 16 of 876 stored rows mention relocation at all, and not one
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

#: Bump when the rules below change meaning; see src/reclassify.py.
RULES_VERSION = 1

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
    # NOT a bare `visa sponsorship`. The bare noun is what an ad uses to say
    # BOTH things -- "visa sponsorship is available" and "visa sponsorship is
    # not available for this role" -- so on its own it only reports that the
    # subject came up, and any refusal the negators below happen not to cover
    # falls through to here and reads as support. The accommodation and
    # flights signals already require the positive word; this now does too,
    # which trades misses (acceptable) for false `provided` (not).
    r"(?:visa\s+)?sponsorship\s+(?:is\s+|may\s+be\s+|will\s+be\s+|can\s+be\s+)?"
    r"(?:available|offered|provided|considered|on offer)",
    r"(?:offers?|offering|provides?|providing|support(?:s|ing)?|eligible for)"
    r"\s+(?:\w+\s+){0,2}visa sponsorship",
    r"(?:we )?sponsor(?:ship)? (?:your )?visa",
]

#: Phrases that mean the opposite. Checked FIRST, because they contain the
#: positive words: "relocation assistance is not provided" matches a signal.
#:
#: A refusal the list misses does not land in `unclear` -- it falls through to
#: the signals, where the positive words it contains by construction return
#: `provided`. So a gap here costs up to 19 points in the wrong direction, and
#: the Australian phrasings below were each found reading rows that had gone
#: the wrong way ("Visa sponsorship is not available for this role" and "This
#: is not a FIFO role" both read as support).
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
    # "we do not offer visa sponsorship", "does not provide relocation
    # assistance", "cannot sponsor visas". The window stops at sentence
    # punctuation so a later, unrelated sentence cannot be dragged in.
    r"(?:do(?:es)?|did|will|would|can|could)\s+not\s+(?:currently\s+)?"
    r"(?:offer|provide|include|cover|support|sponsor|pay for)\b"
    r"[^.;!?]{0,40}?(?:visa|sponsorship|relocation|accommodation|housing|flights?)",
    r"(?:don'?t|doesn'?t|won'?t|can'?t|cannot)\s+(?:currently\s+)?"
    r"(?:offer|provide|include|cover|support|sponsor|pay for)\b"
    r"[^.;!?]{0,40}?(?:visa|sponsorship|relocation|accommodation|housing|flights?)",
    # "Visa sponsorship is not available", "sponsorship not offered".
    r"(?:visa\s+)?sponsorship\s+(?:is |are |will be )?not\b",
    # "This is not a FIFO role" -- the one signal that is a bare noun, and the
    # one an employer negates to say the opposite of what the noun implies.
    r"not\s+(?:an?\s+)?(?:fifo|dido)\b",
    r"non[- ]?(?:fifo|dido)\b",
]

#: Buckets he can reach from home. Everything else has to pay its own way.
COMMUTABLE = ("sydney_metro", "nsw_regional")


#: Buckets where "would he have to move?" cannot be answered at all.
UNASSESSABLE = ("unknown", "")


def needs_relocation(location_bucket: str) -> bool:
    """Whether relocation support is even a relevant question for this row.

    Not for an `unknown` location. It used to be: 19 surfaced rows paid the
    9-point silence penalty under a reason reading "outside Sydney, no
    relocation support stated" when the truth was that the location could not
    be parsed -- 18 of them Prosple listings that state none. That is a false
    statement in score_reason, and a different thing from the decision to
    penalise silence about relocation (2026-08-13), which is about a role
    KNOWN to be out of range and still stands.
    """
    bucket = location_bucket or ""
    return bucket not in COMMUTABLE and bucket not in UNASSESSABLE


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
