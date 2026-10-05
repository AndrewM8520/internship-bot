"""Is this role in his field?

The third gate, and the last one. There are three independent ways a listing
can be wrong for this reader, and each gate alone lets the others through:

    eligibility   what YEAR does it want?          src/eligibility.py
    role level    is it a STUDENT role at all?     src/rolelevel.py
    relevance     is it ENGINEERING?               here

With the first two in place the sheet still carried "Chef de Cuisine",
"Casual Research Assistant" at a medical institute, and a JPMorgan finance
traineeship -- all genuinely student-level roles, none of them mechatronics.
41% of surfaced listings were off-discipline.

The obvious implementation, "require a discipline keyword", drops real work.
`Internship (Grid Solutions)` at Siemens Energy contains no discipline word
at all: the field is implied by the employer. Hence two escape hatches:

  * a listing at a watchlist employer (PLAN.md s6 -- Cochlear, Siemens, ABB,
    Thales…) is relevant by definition. That list exists precisely because
    those companies do the work he wants.
  * only an explicit OFF-topic signal rejects. Silence is `unclear`, which is
    filed rather than surfaced, but is a separate verdict in the sheet so the
    cost of the gate stays visible instead of vanishing.

Nothing is deleted, as everywhere else in this pipeline. `relevance` is a
sheet column; widen `relevance.include` in config.yaml and the next run
re-classifies.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.brokers import matches as broker_match
from src.brokers import names as broker_names
from src.textmatch import word_pattern
from src.watchlist import matches as watchlist_match
from src.watchlist import names as watchlist_names

#: Bump when the rules below change meaning; see src/reclassify.py.
RULES_VERSION = 4

RELEVANT = "relevant"
WATCHLIST = "watchlist"
OFF_TOPIC = "off_topic"
#: A pay-to-intern placement broker, not an employer. See src/brokers.py.
BROKER = "broker"
UNCLEAR = "unclear"

LEVELS = (RELEVANT, WATCHLIST, OFF_TOPIC, BROKER, UNCLEAR)

#: Surfaced to the reader. `unclear` is filed: he asked for precision, and a
#: listing that names neither his field nor a known employer usually is not.
SURFACED_RELEVANCE = (RELEVANT, WATCHLIST)

#: Beyond config's keywords.discipline: the physical-work vocabulary of the
#: informal market (PLAN.md s2.2), which rarely says "mechatronics".
_EXTRA_INCLUDE = (
    r"workshop", r"\blab\b", r"laborator", r"fabricat", r"machin(?:ing|ist)",
    r"assembly", r"\bdraft", r"\bdrawing", r"technical officer", r"\bmaker\b",
    r"\bengineer", r"\bengineering\b", r"\bstem\b", r"\bmechanic",
    r"electr(?:ical|onic)", r"\bhardware\b",
    # NOT a bare `instrument`: it matched "instrumental", which is corporate
    # boilerplate ("you will be instrumental in shaping our team") and made
    # the description pass of this gate fire on almost anything.
    r"\binstrument(?:ation|s)?\b", r"\bmaintenance\b",
    r"\bdesign\b", r"\bmanufactur",
)

#: A title that names an administrative, clinical or teaching JOB is that job,
#: whatever discipline word sits next to it. "Administration Assistant" at
#: Air Dinkum Mechanical Services passed on `mechanical` -- from the employer's
#: name, repeated in the snippet -- and "Medical Laboratory Assistant -
#: Phlebotomist" passed on `laborator`. Checked BEFORE the include pass and
#: before the watchlist hatch: that hatch exists for titles that are SILENT
#: about the field ("Internship (Grid Solutions)"), and these are not silent.
#:
#: Measured 2026-09-19 on the 583 surfaced rows left after apprentices and
#: brokers: 37 vetoed, every one read by hand, none of them engineering work.
#:
#: A title threshold on description hits was tried first and was worse: "two
#: or more distinct hits" filed "AEMO Internship Pool 2026/27" and "GHD Summer
#: Internship Program" while keeping the admin assistants, whose snippets say
#: electrical, mechanic AND mechanical.
#:
#: Deliberately absent:
#:   administrator -- "Systems/Network Administrator Intern" is IT, and IT
#:                    stays in (DECIDED 2026-08-12).
#:   sales         -- "Technical Sales Engineering Intern" is a real internship
#:                    (and \bsales\b is already a title exclude for the rest).
#:   trade/workshop/lab assistant -- the informal market PLAN.md s2.2 targets.
_TITLE_VETO = (
    r"\badministration\b", r"\badministrative\b", r"\badmin\b",
    r"business administrat", r"\breceptionist\b", r"\bpayroll\b",
    r"phlebotom", r"\bpathology\b", r"patient care", r"\bdental\b",
    r"\bteacher\b", r"\bassessor\b", r"specimen reception", r"data entry",
)

#: ...unless the title ALSO names hands-on work. "Workshop & Administration
#: Assistant" at a driveshaft shop is the informal market, with paperwork.
_VETO_OVERRIDE = (r"\bworkshop\b",)

#: Explicitly NOT his field. Matched against the title first, because a
#: description can mention "our engineering team" on a hospitality ad.
_DEFAULT_EXCLUDE = (
    r"\bchef\b", r"\bcuisine\b", r"barista", r"waiter", r"waitress",
    r"hospitality", r"\bkitchen\b", r"\bretail\b", r"\bsales\b", r"cashier",
    r"\bnurs(?:e|ing)\b", r"\bmidwif", r"\bdental\b", r"pharmac",
    r"physiothera", r"\bclinical\b", r"oncolog", r"\bmedicine\b",
    r"\bteacher\b", r"teaching", r"\btutor\b", r"childcare", r"\bnanny\b",
    r"\baccount(?:ant|ing)\b", r"\baudit", r"\btax\b", r"\bbanking\b",
    r"\bfinance\b", r"\bfinancial\b", r"\binvestment\b", r"\bactuar",
    r"\blaw\b", r"\blegal\b", r"paralegal", r"\bsolicitor\b",
    # NOT a bare \bhr\b: it matches "8 hr shifts" and killed a real
    # traineeship when descriptions were still being scanned for rejections.
    r"\bmarketing\b", r"human resources", r"recruit",
    r"\bjournalis", r"\bfashion\b", r"\bbeauty\b", r"\bfitness\b",
    r"social work", r"\bpsycholog", r"\bveterinar", r"agricultur",
    r"\bhotel\b", r"\btravel\b", r"\bevent", r"\bcustomer service\b",
)


@dataclass
class RelevanceResult:
    level: str = UNCLEAR
    evidence: str = ""


class RelevanceClassifier:
    def __init__(self, config=None):
        include_terms: list[str] = []
        title_only: list[str] = []
        exclude_terms = list(_DEFAULT_EXCLUDE)
        veto_terms = list(_TITLE_VETO)
        watchlist: list[str] = []
        self.brokers = broker_names(config)

        if config is not None:
            # Whole words only. These are plain terms, not patterns, and
            # src/score.py reads the very same list through the same helper --
            # compiled as bare substrings here, "cad" matched *Academic* and
            # *Arcade*, "fea" matched *Feasibility* and "inventor" matched
            # *Inventory*, each one a pass through a gate.
            for group in ("discipline", "domain_bonus"):
                for term in config.get(f"keywords.{group}", []) or []:
                    include_terms.append(word_pattern(str(term)))
            watchlist.extend(watchlist_names(config))
            extra = config.get("relevance.include", None)
            if extra:
                include_terms.extend(str(p) for p in extra)
            title_only = [str(p) for p in config.get("relevance.include_title", None) or []]
            override = config.get("relevance.exclude", None)
            if override:
                exclude_terms = [str(p) for p in override]
            veto = config.get("relevance.title_veto", None)
            if veto is not None:
                veto_terms = [str(p) for p in veto]

        include_terms.extend(_EXTRA_INCLUDE)
        self.include = [re.compile(p, re.IGNORECASE) for p in include_terms]
        #: What passes a TITLE, which is `include` plus terms too common in
        #: prose to trust anywhere else. "software", "data analyst" and "AI"
        #: name the job when they are the title; in a description they are
        #: every employer's boilerplate ("our data-driven team"), and a
        #: description hit is a gate pass.
        self.include_title = self.include + [
            re.compile(p, re.IGNORECASE) for p in title_only
        ]
        self.exclude = [re.compile(p, re.IGNORECASE) for p in exclude_terms]
        self.title_veto = [re.compile(p, re.IGNORECASE) for p in veto_terms]
        self.veto_override = [re.compile(p, re.IGNORECASE) for p in _VETO_OVERRIDE]
        self.watchlist = watchlist

    def _match(self, patterns, text: str) -> str | None:
        for pattern in patterns:
            found = pattern.search(text)
            if found:
                return found.group(0)
        return None

    def classify(self, title: str, description: str = "",
                 company_norm: str = "") -> RelevanceResult:
        title = title or ""

        # Who is advertising comes before what they say: a broker's titles are
        # written to look exactly like the listings this gate exists to pass.
        broker = broker_match(company_norm, self.brokers)
        if broker:
            return RelevanceResult(
                BROKER, f"pay-to-intern broker: {broker} (config brokers.names)"
            )

        vetoed = self._match(self.title_veto, title)
        if vetoed and not self._match(self.veto_override, title):
            return RelevanceResult(OFF_TOPIC, f'title names another job: "{vetoed}"')

        # A watchlist employer is relevant whatever the ad says. PLAN.md s6's
        # list is the answer to "who does the work I want". Matched through
        # src/watchlist.py, so this reader and src/score.py cannot answer the
        # same question differently: raw containment here made "abbott" a
        # match for `abb` -- relevant by definition, gate bypassed, and no
        # watchlist bonus from the reader that disagreed.
        if watchlist_match(company_norm, self.watchlist):
            # ...unless the title itself names another field. The hatch is for
            # a title that is SILENT ("Internship (Grid Solutions)"); "Finance
            # Intern" at Boeing and "Clinical Trial Assistant" at Cochlear are
            # not silent, and on 2026-09-19 the latter was the best-scoring
            # listing in the store. A discipline word in the title still wins,
            # as it does for everyone else.
            off = self._match(self.exclude, title)
            if off and not self._match(self.include_title, title):
                return RelevanceResult(
                    OFF_TOPIC, f'title: "{off}" (watchlist employer, other field)'
                )
            return RelevanceResult(WATCHLIST, f"watchlist employer: {company_norm}")

        # Discipline in the TITLE beats an off-topic word elsewhere:
        # "Mechanical Engineering Intern, Medical Devices" is relevant.
        hit = self._match(self.include_title, title)
        if hit:
            return RelevanceResult(RELEVANT, f'title: "{hit}"')

        off = self._match(self.exclude, title)
        if off:
            return RelevanceResult(OFF_TOPIC, f'title: "{off}"')

        hit = self._match(self.include, description or "")
        if hit:
            return RelevanceResult(RELEVANT, f'description: "{hit}"')

        # Deliberately no off-topic pass over the description. Positive
        # evidence may come from anywhere; REJECTION has to come from the
        # title. Scanning descriptions for negatives rejected a real
        # traineeship on the word "financial" appearing in boilerplate, and
        # an unmatched listing lands in `unclear` anyway -- which is filed
        # too, but honestly labelled rather than confidently wrong.
        return RelevanceResult(UNCLEAR, "names neither his field nor a known employer")


def classify_job(job, classifier: RelevanceClassifier) -> RelevanceResult:
    return classifier.classify(job.title, job.description, job.company_norm)
