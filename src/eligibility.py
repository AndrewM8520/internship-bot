"""Year-level eligibility classification.

The heaviest single component in the system (PLAN.md s2), and the one where
the obvious implementation is actively harmful. All three of these contain the
literal string "penultimate year":

    "penultimate year preferred, but we welcome all students"   -> soft_penultimate
    "not restricted to penultimate year students"               -> open
    "if you are beyond your penultimate year, see our graduate"  -> open

Naive substring matching labels all three `penultimate_only`, and PLAN.md s9
excludes that class from the digest entirely -- so the single most valuable
listing type is exactly the one a naive classifier destroys. Hence the
sentence-scoped negation pass in _match_signals().

Two further departures from PLAN.md s8.1, both deliberate:

* `final_year` is its own verdict rather than being folded into
  `penultimate_only`. They are different cohorts reachable in different years
  (2028 vs 2029); merging them corrupts the 2028 reconnaissance map that s2.3
  says is a core purpose of the project.
* Graduation years and credit-point thresholds are EXTRACTED and compared
  against the profile, not string-matched against hardcoded literals. Literals
  go stale, and they silently miss "graduating in 2029 or 2030" -- a listing
  the user IS eligible for.

Output is a verdict plus a separate confidence, because PLAN.md's single
`unclear` value was conflating "genuinely soft-gated, go read it" (rare, high
value) with "I could not tell" (common, low value).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date

#: Bump when the rules below change meaning; see src/reclassify.py.
RULES_VERSION = 2

INCLUSIVE = "inclusive"
EXCLUSIVE = "exclusive"
STRONG = "strong"
WEAK = "weak"

_WS = re.compile(r"\s+")
_TAG = re.compile(r"<[^>]+>")
_SENTENCE_BREAK = re.compile(r"[.!?;\n]+")

# Left boundary: without it this matched the "graduate" inside
# "undergraduate", and John Holland's "NWPA Undergraduate Program 2027" was
# filed as a 2027 graduate intake.
_GRAD_YEAR = re.compile(
    r"(?<![a-z])graduat\w*(?P<tail>[^.;!?]{0,60})", re.IGNORECASE
)
_YEAR = re.compile(r"\b(20\d\d)\b")
#: Words after which a year is no longer about WHEN SOMEONE GRADUATES. The
#: tail is cut at the first one. Each is a live false negative, 2026-09-19:
#:
#:   "...the Association of Graduate Employers for 2025"   an award, on nbn's
#:        Summer Internship - Mechatronics Engineering: the best-matched
#:        listing in the store, filed `graduates_only` by a marketing blurb
#:   "Graduates / Vacation Applications close 31 Jan 2027"  a closing date
#:   "Graduate & Internship SA 2026"                        a second cohort
#:
#: Narrowed rather than rebuilt around requirement verbs ("graduating in"):
#: of the 58 rows this rule decided, 52 were right -- "Graduate Engineer 2027",
#: "2027 Start (BS/MS)" -- and none of those says "graduating".
_YEAR_TAIL_STOP = re.compile(
    r"\bemployers?\b|\bapplications?\b|\bclos(?:e|es|ed|ing)\b|\bdeadline\b"
    r"|\bintern|\bvacation\b|\bawards?\b|\branked\b",
    re.IGNORECASE,
)
#: A graduates-only phrase offered as an ALTERNATIVE to being a student:
#: "ideal for a student or recent graduate", "an intern or recent graduate",
#: "just starting your degree, nearing graduation, or have recently
#: graduated". The text immediately before the match ends in a disjunction.
#: The match is dropped, not inverted -- "students or graduates" says nothing
#: about WHICH students, so the honest answer is `unknown`, never `open`.
_DISJUNCTION_BEFORE = re.compile(
    r"(?:\bor|/|&)\s+(?:(?:have|are|a|an)\s+){0,2}$", re.IGNORECASE
)
#: Title words naming a student cohort. When one shares a title with a
#: graduates-only title signal ("Undergraduate/Graduate Engineer",
#: "Cadet/Graduate Engineer"), the ad is for both and the title decides
#: nothing. NOT junior/assistant: "Graduate/Junior Engineer" is a graduate role.
_STUDENT_COHORT_TITLE = re.compile(
    r"undergraduate|\bcadet|\bintern(?:ship)?s?\b|\bvacation\b|\bstudents?\b"
    r"|\btrainee",
    re.IGNORECASE,
)
#: "2027 or later" and "graduating from 2027 onwards" say the same thing, and
#: only the first used to be read that way -- the pattern required the word
#: "or". Without the open-ended expansion the accepted set is exactly {2027},
#: so a 2029 graduate was filed `graduates_only` at HIGH confidence: an
#: eligible listing hidden from the digest, confidently.
_OPEN_ENDED_LATER = re.compile(
    r"\bor\s+(?:later|beyond|after|onwards?)\b"
    r"|\b(?:from\s+)?20\d\d\s+(?:and\s+)?(?:onwards?|beyond|later)\b"
    r"|\bin\s+or\s+after\b"
    r"|\b(?:from|after)\s+20\d\d\s+onward",
    re.IGNORECASE,
)
_OPEN_ENDED_EARLIER = re.compile(r"\bor\s+(?:earlier|before|prior)\b", re.IGNORECASE)
_CREDIT_POINTS = re.compile(
    r"(?:completed|complete|minimum of|at least|have)\s+"
    r"(?:[^.;!?]{0,25}?)(\d{2,3})\s*(?:credit\s*points?|cp\b|units?\b)",
    re.IGNORECASE,
)


@dataclass
class Match:
    kind: str                 # inclusive | exclusive
    strength: str             # strong | weak
    verdict: str | None
    text: str                 # the phrase that matched
    context: str              # surrounding words, for auditing
    negated: bool = False
    origin: str = "body"      # body | title | year | credit_points
    #: "ideally in your penultimate year": stated as a preference.
    softened: bool = False

    def describe(self) -> str:
        prefix = "NOT " if self.negated else ("PREFERRED " if self.softened else "")
        return f'{prefix}"{self.text}" [{self.origin}] …{self.context}…'


@dataclass
class EligibilityResult:
    verdict: str = "unknown"
    confidence: str = "low"
    evidence: str = ""
    matches: list[Match] = field(default_factory=list)
    reason: str = ""


def _clean(text: str) -> str:
    text = html.unescape(text or "")
    text = _TAG.sub(" ", text)
    return _WS.sub(" ", text).strip().lower()


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    spans, start = [], 0
    for m in _SENTENCE_BREAK.finditer(text):
        if m.start() > start:
            spans.append((start, m.start()))
        start = m.end()
    if start < len(text):
        spans.append((start, len(text)))
    return spans


def _containing_sentence(
    spans: list[tuple[int, int]], pos: int, length: int
) -> tuple[int, int]:
    """The sentence `pos` sits in, or the whole text if it sits in none.

    A match starting on a sentence-break character belongs to no span, and
    the old (0, 0) answer made the negator window degenerate -- it clipped to
    nothing, so "we are NOT able to offer this" would stop negating. Falling
    back to the whole text is the safe direction: a wider window can only
    find more negators, and this classifier's whole discipline is that it
    would rather miss than assert.

    Unreachable with the current signal patterns; cheap insurance against the
    next one that starts with punctuation.
    """
    for lo, hi in spans:
        if lo <= pos < hi:
            return lo, hi
    return 0, length


class EligibilityClassifier:
    def __init__(self, config, *, today: date | None = None):
        self.today = today or date.today()
        self.graduation_year = int(config.get("profile.graduation_year", 2029))
        self.penultimate_year = int(
            config.get("profile.penultimate_year", self.graduation_year - 1)
        )
        self.window_before = int(config.get("eligibility.window_before", 60))
        self.window_after = int(config.get("eligibility.window_after", 40))

        self._negators = [
            re.compile(p, re.IGNORECASE)
            for p in config.get("eligibility.negators", []) or []
        ]
        # Same sentence-scoped window as the negators, different meaning. A
        # negator INVERTS a strong match ("not restricted to penultimate" is
        # an invitation). A dismisser only says the phrase is not about who
        # may apply, so the match is dropped and proves nothing either way.
        self._dismissers = [
            re.compile(p, re.IGNORECASE)
            for p in config.get("eligibility.dismissers", []) or []
        ]
        # A preference is not a requirement. Applied to penultimate_only
        # alone: "ideally suited to a recent graduate" on a full-time junior
        # role is not an invitation to a first-year, and the verdict it would
        # produce is labelled "penultimate preferred".
        self._softeners = [
            re.compile(p, re.IGNORECASE)
            for p in config.get("eligibility.softeners", []) or []
        ]
        self._signals = self._compile(config.get("eligibility.signals", []) or [])
        self._title_signals = self._compile(
            config.get("eligibility.title_signals", []) or []
        )
        self._student_title = [
            re.compile(p, re.IGNORECASE)
            for p in config.get("eligibility.student_title_patterns", []) or []
        ]

        # Earliest calendar year each verdict becomes reachable. Used to pick
        # between co-occurring exclusive signals: "penultimate or final year"
        # is reachable in 2028, so it belongs in the 2028 recon bucket.
        self._reachable = {
            "penultimate_only": self.penultimate_year,
            "final_year": self.graduation_year,
            "graduates_only": self.graduation_year + 1,
        }

    @staticmethod
    def _compile(raw: list[dict]) -> list[tuple[re.Pattern, dict]]:
        return [(re.compile(s["pattern"], re.IGNORECASE), s) for s in raw]

    # -- signal detection ----------------------------------------------------

    def _negated(self, text: str, spans, start: int, end: int) -> bool:
        """Look for a negator near the match, scoped to its own sentence.

        Sentence scoping is what keeps a broad negator like `\\bnot\\b` sane:
        "We are not able to sponsor visas. Penultimate year students only."
        must not read as a negation.
        """
        s_lo, s_hi = _containing_sentence(spans, start, len(text))
        return self._nearby(self._negators, text, spans, start, end)

    def _nearby(self, patterns, text: str, spans, start: int, end: int) -> bool:
        s_lo, s_hi = _containing_sentence(spans, start, len(text))
        lo = max(s_lo, start - self.window_before)
        hi = min(s_hi, end + self.window_after)
        window = text[lo:start] + " " + text[end:hi]
        return any(p.search(window) for p in patterns)

    def _match_signals(self, text: str, compiled, origin: str) -> list[Match]:
        spans = _sentence_spans(text)
        found: list[Match] = []
        for pattern, spec in compiled:
            for m in pattern.finditer(text):
                kind = spec.get("kind", EXCLUSIVE)
                strength = spec.get("strength", STRONG)
                if kind == EXCLUSIVE:
                    if self._nearby(self._dismissers, text, spans, m.start(), m.end()):
                        continue
                    if (spec.get("verdict") == "graduates_only"
                            and _DISJUNCTION_BEFORE.search(text[:m.start()][-30:])):
                        continue
                negated = (
                    kind == EXCLUSIVE
                    and self._negated(text, spans, m.start(), m.end())
                )
                lo = max(0, m.start() - self.window_before)
                hi = min(len(text), m.end() + self.window_after)
                found.append(
                    Match(
                        kind=kind,
                        strength=strength,
                        verdict=spec.get("verdict"),
                        text=m.group(0),
                        context=text[lo:hi],
                        negated=negated,
                        origin=origin,
                        softened=(
                            kind == EXCLUSIVE and not negated
                            and spec.get("verdict") == "penultimate_only"
                            and self._nearby(self._softeners, text, spans,
                                             m.start(), m.end())
                        ),
                    )
                )
        return found

    def _match_years(self, text: str) -> list[Match]:
        """Extract graduation years and compare them to the profile.

        A hardcoded list of literals ("graduating in 2027", "graduating in
        2028") goes stale and misses the inverse case: a listing that says
        "graduating in 2029 or 2030" matches no literal, falls through to
        'no requirement mentioned', and gets the right answer for the wrong
        reason -- unauditably.
        """
        out: list[Match] = []
        for m in _GRAD_YEAR.finditer(text):
            tail = m.group("tail")
            stop = _YEAR_TAIL_STOP.search(m.group(0))
            if stop:
                tail = m.group(0)[:stop.start()]
            years = sorted({int(y) for y in _YEAR.findall(tail)})
            if not years:
                continue
            accepted = set(years)
            if _OPEN_ENDED_LATER.search(tail):
                accepted |= set(range(min(years), min(years) + 12))
            if _OPEN_ENDED_EARLIER.search(tail):
                accepted |= set(range(max(years) - 12, max(years) + 1))
            if len(years) == 2 and years[1] - years[0] <= 6:
                accepted |= set(range(years[0], years[1] + 1))

            context = text[max(0, m.start() - 20):min(len(text), m.end() + 20)]
            if self.graduation_year in accepted:
                out.append(Match(
                    kind=INCLUSIVE, strength=STRONG, verdict=None,
                    text=m.group(0)[:80], context=context, origin="year",
                ))
            else:
                latest = max(accepted)
                if self.penultimate_year in accepted:
                    verdict = "penultimate_only"
                elif latest <= self.today.year:
                    verdict = "graduates_only"
                elif latest < self.penultimate_year:
                    verdict = "graduates_only"
                else:
                    verdict = "final_year"
                out.append(Match(
                    kind=EXCLUSIVE, strength=STRONG, verdict=verdict,
                    text=m.group(0)[:80], context=context, origin="year",
                ))
        return out

    def _match_credit_points(self, text: str) -> list[Match]:
        """Credit-point thresholds are institution-specific -- 96cp means
        something different at UNSW than at Macquarie -- so the number is
        recorded as evidence and treated as a strong-but-not-conclusive
        penultimate signal rather than evaluated.
        """
        out: list[Match] = []
        for m in _CREDIT_POINTS.finditer(text):
            context = text[max(0, m.start() - 20):min(len(text), m.end() + 30)]
            out.append(Match(
                kind=EXCLUSIVE, strength=WEAK, verdict="penultimate_only",
                text=m.group(0), context=context, origin="credit_points",
            ))
        return out

    def _is_student_title(self, title: str) -> bool:
        return any(p.search(title or "") for p in self._student_title)

    # -- the verdict ---------------------------------------------------------

    def classify(
        self,
        text: str,
        *,
        text_is_complete: bool,
        title: str = "",
    ) -> EligibilityResult:
        body = _clean(text)
        title_clean = _clean(title)

        matches: list[Match] = []
        matches += self._match_signals(body, self._signals, "body")
        matches += self._match_signals(title_clean, self._title_signals, "title")
        matches += self._match_years(body)
        matches += self._match_credit_points(body)

        both_cohorts = False
        if _STUDENT_COHORT_TITLE.search(title_clean):
            kept = [
                m for m in matches
                # Only a signal that SAYS graduate. "ML Engineer Intern - 2027
                # Start (PhD)" also has a student word in it, and is a PhD
                # internship all the same.
                if not (m.origin == "title" and m.kind == EXCLUSIVE
                        and m.verdict == "graduates_only"
                        and "graduat" in m.text)
            ]
            both_cohorts = len(kept) != len(matches)
            matches = kept

        strong_inclusive: list[Match] = []
        active_exclusive: list[Match] = []
        weak_inclusive: list[Match] = []

        softened: list[Match] = []

        for m in matches:
            if m.kind == INCLUSIVE:
                (strong_inclusive if m.strength == STRONG else weak_inclusive).append(m)
            elif m.softened:
                softened.append(m)
            elif m.negated:
                # A negated STRONG exclusive is an affirmatively inclusive
                # statement ("not restricted to penultimate year students").
                # A negated WEAK one ("see our graduate program") is merely a
                # cross-reference -- drop it rather than read it as an
                # invitation.
                if m.strength == STRONG:
                    strong_inclusive.append(m)
            else:
                active_exclusive.append(m)

        result = EligibilityResult(matches=matches)

        if strong_inclusive and (active_exclusive or softened):
            result.verdict = "soft_penultimate"
            result.reason = "inclusive language alongside a year restriction"
            drivers = strong_inclusive[:2] + (active_exclusive or softened)[:2]
        elif strong_inclusive:
            result.verdict = "open"
            result.reason = "explicitly open to the user's year level"
            drivers = strong_inclusive[:3]
        elif softened and not any(m.strength == STRONG for m in active_exclusive):
            # Only when nothing STRONG also restricts it: "ideally penultimate;
            # must be in your final year" is still a final-year ad. A weak
            # match does not count -- Aurecon's ad goes on to say "explore
            # pathways into our Graduate Program", a cross-reference, and
            # with the preference set aside that was the only thing left.
            result.verdict = "soft_penultimate"
            result.reason = "year level stated as a preference, not a requirement"
            drivers = softened[:2]
        elif active_exclusive:
            result.verdict = min(
                (m.verdict for m in active_exclusive if m.verdict),
                key=lambda v: self._reachable.get(v, 9999),
                default="unknown",
            )
            result.reason = "year restriction stated, no inclusive language"
            drivers = [m for m in active_exclusive if m.verdict == result.verdict][:3]
        elif text_is_complete and self._is_student_title(title_clean):
            result.verdict = "open"
            result.reason = (
                "no year requirement in the full description, student-level title"
            )
            drivers = weak_inclusive[:2]
        else:
            result.verdict = "unknown"
            result.reason = (
                "description is a snippet; absence of year language proves nothing"
                if not text_is_complete
                else "no year language and no student-level title"
            )
            drivers = weak_inclusive[:2]

        result.confidence = self._confidence(
            result.verdict, strong_inclusive, active_exclusive,
            weak_inclusive, text_is_complete,
        )
        if result.verdict == "soft_penultimate" and result.confidence == "low":
            result.confidence = "medium"      # real text, read as a preference
        result.evidence = " | ".join(d.describe() for d in drivers)[:600]
        if both_cohorts and not result.evidence:
            result.reason = "title names both a student and a graduate cohort"
            result.evidence = result.reason
        return result

    def _confidence(
        self, verdict, strong_inclusive, active_exclusive, weak_inclusive, complete
    ) -> str:
        has_direct = any(
            m.strength == STRONG and not m.negated
            for m in strong_inclusive + active_exclusive
        )
        resolved_by_negation = any(m.negated for m in strong_inclusive)

        if has_direct and not resolved_by_negation:
            # A snippet match is real text, so it is not 'low' -- but a snippet
            # can still be contradicted by the part we never saw, so it never
            # reaches 'high' either.
            return "high" if complete else "medium"
        if strong_inclusive or active_exclusive:
            return "medium"
        return "low"


def classify_job(job, classifier: EligibilityClassifier) -> EligibilityResult:
    """Classify against title + description together."""
    return classifier.classify(
        job.description,
        text_is_complete=job.description_is_complete,
        title=job.title,
    )
