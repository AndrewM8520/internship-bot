"""Is this a student-level role at all?

A separate question from src/eligibility.py, which asks what YEAR a listing
wants. Both have to be answered, and answering only the second is what filled
the sheet with senior hardware engineers and one Senior Anthropologist: those
listings never mention a year level, so the eligibility classifier correctly
returns `unknown`, and `unknown` was being surfaced.

The rule here is the inverse of eligibility's, and deliberately so:

  * eligibility treats silence as ignorance -- no year language means
    `unknown`, never `open`, because absence of a requirement is not
    permission.
  * role level treats silence as absence. A listing titled "Software
    Engineer" that never says intern, cadet, vacation, junior or assistant is
    not a student role. Employers advertising student work say so in the
    title; it is the whole point of the ad.

That asymmetry is defensible because the two errors are not symmetric. Wrongly
surfacing a professional role costs attention every week and trains the reader
to skim past the digest. Wrongly filing a student role costs one listing,
which is still in the sheet and still findable.

Nothing is ever deleted. `professional` and `unclear` rows stay in the store
with their scores, exactly like the `penultimate_only` rows PLAN.md s2.3 keeps
as the 2028 calendar -- they are the record of what the market looks like.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from src.textmatch import first_match

#: Bump when the rules below change meaning, so src/reclassify.py re-runs
#: them over rows already in the store. Config edits are picked up without it.
RULES_VERSION = 6

STUDENT = "student"
ENTRY = "entry"
GRADUATE = "graduate"
PROFESSIONAL = "professional"
#: A trade apprenticeship. DECIDED 2026-09-19: filed, not surfaced. It used to
#: be a STUDENT marker, on the reasoning that an apprentice is a learner --
#: true, and beside the point: it is a four-year trade qualification, not
#: work an engineering undergraduate does over summer. Measured that day, 424
#: of the 1,053 surfaced rows (40%) were Apprentice Welder / Boilermaker /
#: Maintenance Fitter / Electrician, and the single largest score tie in the
#: store (233 rows at 17.8) was interstate apprenticeships indistinguishable
#: from one another.
#:
#: Its own level rather than `professional`, so the sheet says why a row was
#: filed and the run report can count them.
APPRENTICE = "apprentice"
UNCLEAR = "unclear"

LEVELS = (STUDENT, ENTRY, GRADUATE, PROFESSIONAL, APPRENTICE, UNCLEAR)

#: The levels a first-year should actually be shown. Everything else stays in
#: the sheet and out of the digest.
SURFACED_LEVELS = (STUDENT, ENTRY)

_DEFAULTS = {
    "student": [
        r"intern(?:ship)?s?\b", r"vacation(?:er|ers)?\b", r"undergraduate",
        r"undergrad\b", r"\bstudents?\b", r"cadet(?:ship)?s?\b",
        r"trainee(?:ship)?s?\b", r"work experience",
        r"summer (?:program|programme|scholar)", r"industrial placement",
        # Left boundary: a bare `co-?op` matched inside "Scoop".
        r"\bplacement\b", r"(?<!\w)co-?op\b", r"scholarship",
    ],
    "apprentice": [
        r"apprentice(?:ship)?s?\b",
    ],
    "entry": [
        # `assistants?`: employers advertising several of the same opening
        # title it in the plural ("Trade Assistants", "Workshop trade
        # assistants"), and the singular pattern missed every one of them.
        # They reached the digest only through the description rescue, so
        # narrowing that rescue is what exposed the gap.
        r"\bjunior\b", r"\bjnr\b", r"\bassistants?\b", r"\bcasual\b",
        r"entry[- ]level", r"\bdrafter\b", r"draftsperson", r"draughts(?:man|person)",
        r"no experience", r"\bstarter\b", r"\bwork ?ready\b",
        # PLAN.md s2.2's informal market: "Lab Operations Associate
        # (Part-Time)" is the shape of work a first year actually gets, and
        # it says neither intern nor junior.
        r"part[- ]?time", r"\bweekend\b", r"\bvacation work\b",
    ],
    "graduate": [
        r"\bgraduates?\b", r"\bgrad\b",
    ],
    "professional": [
        r"\bsenior\b", r"\bsnr\b", r"\bprincipal\b", r"\blead\b", r"\bleader\b",
        r"head of\b", r"\bmanager\b", r"\bdirector\b", r"\bchief\b",
        r"\bsupervisor\b", r"\bspecialist\b", r"\bconsultant\b", r"\barchitect\b",
        r"\bexpert\b", r"\badvisor\b", r"\badviser\b", r"\bexecutive\b",
        r"\bfitter\b", r"\btechnician\b", r"\bmechanic\b", r"\belectrician\b",
        r"\bforeman\b", r"\bsuperintendent\b", r"\bregistered\b",
        r"\b(?:[3-9]|1\d)\+?\s*years", r"\bii+\b", r"\blevel [2-9]\b",
    ],
}

#: Only these are trusted from the description. A description mentioning
#: "our graduate program" on a senior ad must not promote it.
_DESCRIPTION_TRUSTED = ("student", "entry")

#: …and only these PHRASES, which is a much shorter list than the title one.
#:
#: The rescue itself is right -- "Mechanical Engineering - Summer 2027" whose
#: text says "12 week internship" is a student role. The breadth was not.
#: Trusting the full title lexicon in prose promoted on wording that is not
#: about the role at all: "casual dress code" -> entry, "we offer scholarship
#: opportunities to staff" -> student, "flexible part-time options" -> entry.
#: Each of those is a role-gate pass for a possibly professional listing,
#: which is the expensive direction (README "Three gates").
#:
#: So a description has to name the ARRANGEMENT -- an internship, a
#: cadetship, an apprenticeship, work experience -- not merely use a word
#: that also appears in one.
_DESCRIPTION_DEFAULTS = {
    "student": [
        # No `apprentice`: with it, "Boilermaker", "Workshop Leading Hand" and
        # "Trainer/Assessor - Electrical" were rescued to `student` because
        # the ad mentioned supervising apprentices (14 surfaced rows,
        # 2026-09-19, every one of them noise).
        r"intern(?:ship)?s?\b", r"cadet(?:ship)?s?\b",
        r"work experience", r"industrial placement",
        r"vacation (?:program(?:me)?|student|work|scheme)",
        r"summer (?:program(?:me)?|scholar)",
        r"undergraduate (?:program(?:me)?|placement)",
    ],
    "entry": [
        r"entry[- ]level",
        r"no (?:prior |previous )?experience (?:is )?(?:required|necessary|needed)",
        r"first[- ]year students?",
        # A job BOARD's own categorisation, which src/parsers/macquarie.py
        # writes into the description ("Casual and part-time listing from MQ
        # Student Employment"): a title like "Production Operators" says
        # nothing about casual work; the section it sat under does. Only the
        # word "listing" -- the wider "casual/part-time position|role|job"
        # was tried first (2026-09-25) and promoted a clinical nurse, a TAFE
        # lecturer and an RPEQ engineer on prose about part-time SENIOR
        # work, 3 noise rows of 4. This form never occurs in prose.
        r"\b(?:casual|part[- ]time) listing\b",
        # DECIDED 2026-10-18: the newsletter's "Jobs open to international
        # students" section is the student job board's part-time work, which
        # is all an international student may legally do in term. It does
        # not say "casual", so "Electronics Tester and Assembler" at
        # FlameStop -- exactly the work he asked for -- was filed. Title
        # signals still come first: "Graduate Trader", "Account executive"
        # and "Associate, Fund Management" stay graduate / professional.
        r"\bopen to international students listing\b",
    ],
}


#: The mirror of the `casual/part-time listing` rescue above: the board's
#: own categorisation, in the one form a parser writes and prose never does.
_FULL_TIME_LISTING = re.compile(r"\bfull[- ]time listing\b", re.IGNORECASE)
#: Entry words that name a CAREER STAGE, not an arrangement. On their own
#: they describe a permanent job for someone who has the degree.
_CAREER_STAGE = re.compile(r"\bjunior\b|\bjnr\b|entry[- ]level", re.IGNORECASE)
#: The board's own "this is casual / student work" note (see
#: _DESCRIPTION_DEFAULTS), which keeps a junior title an entry role.
_CASUAL_LISTING = re.compile(
    r"\b(?:casual|part[- ]time) listing\b|\bopen to international students listing\b",
    re.IGNORECASE,
)
_CASUAL_TITLE = re.compile(r"\b(?:casual|part[- ]?time)\b", re.IGNORECASE)


@dataclass
class RoleLevelResult:
    level: str = UNCLEAR
    evidence: str = ""
    from_title: bool = True


class RoleLevelClassifier:
    def __init__(self, config=None):
        raw = {}
        if config is not None:
            raw = config.get("role_level.patterns", None) or {}
        merged = {**_DEFAULTS, **raw}
        self.patterns = {
            level: [re.compile(p, re.IGNORECASE) for p in patterns]
            for level, patterns in merged.items()
        }
        self.description_patterns = {
            level: [re.compile(p, re.IGNORECASE) for p in patterns]
            for level, patterns in _DESCRIPTION_DEFAULTS.items()
        }

    def _casual_technician(self, title: str) -> bool:
        """Casual / part-time, and `technician` is the only professional word."""
        if not _CASUAL_TITLE.search(title):
            return False
        hits = {p.pattern for p in self.patterns.get(PROFESSIONAL, []) if p.search(title)}
        return bool(hits) and hits <= {r"\btechnician\b"}

    def _junior_only(self, title: str, description: str) -> bool:
        """The only entry signal is a career-stage word, and no board has
        vouched for the listing as casual or student work."""
        hits = [p for p in self.patterns.get(ENTRY, []) if p.search(title)]
        if not hits or not all(_CAREER_STAGE.fullmatch(p.search(title).group(0))
                               for p in hits):
            return False
        return not _CASUAL_LISTING.search(description or "")

    def classify(self, title: str, description: str = "") -> RoleLevelResult:
        title = title or ""

        # Order is load-bearing, and it is student, apprentice, professional,
        # entry:
        #
        #   student first  -- "Cadet Civil Technical Officer" is a cadetship
        #                     that happens to contain a professional noun. It
        #                     also means "2027 Cadets, Apprentices, Trainees
        #                     Intake" passes on the cadet marker: only a title
        #                     whose ONLY student-ish word is "apprentice" is
        #                     filed as one.
        #   apprentice     -- BEFORE professional, or "Apprentice Fitter" reads
        #                     as `professional` on "fitter": filed either way,
        #                     but for the wrong stated reason.
        #   professional   -- BEFORE entry, because the entry signals are the
        #                     weak ones. "Senior Engineer (Part-Time)" is a
        #                     senior role; checking entry first would read
        #                     "part-time" and call it entry level.
        #   entry last     -- so it only claims titles nothing stronger did.
        full_time = _FULL_TIME_LISTING.search(description or "")
        for level in (STUDENT, APPRENTICE, PROFESSIONAL, ENTRY, GRADUATE):
            hit = first_match(self.patterns.get(level, []), title)
            if not hit:
                continue
            if level == PROFESSIONAL and self._casual_technician(title):
                # DECIDED 2026-10-18 (his "hands-on casual work counts"):
                # "Casual Laboratory Technician", "Laboratory Technician,
                # Part-Time", "Service Technician (Casual)" were filed as
                # professional on the word technician -- 8 rows in the store.
                # A technician is a job, not a seniority; the title saying
                # casual is the stronger signal. Licensed trades (electrician,
                # fitter, mechanic) and every seniority word still win.
                arrangement = _CASUAL_TITLE.search(title).group(0)
                return RoleLevelResult(ENTRY, f'title: "{arrangement}" (technician)')
            if level == ENTRY and full_time:
                # DECIDED 2026-10-05: a job board's own "Full-time" section
                # outranks a weak entry word. "Junior Project Engineer" from
                # the Macquarie newsletter's Full-time list is a permanent
                # job, and it was shown to a first-year in every edition. A
                # STUDENT title ("Student Urban Planner", "Graduate Teacher
                # Intern") was matched above and is untouched.
                return RoleLevelResult(
                    PROFESSIONAL,
                    f'board section: "{full_time.group(0)}" (title: "{hit}")',
                    from_title=False,
                )
            if level == ENTRY and self._junior_only(title, description):
                # DECIDED 2026-11-17, his call. "Junior Network Engineer",
                # "Junior Full Stack Engineer", "Graduate / Junior Embedded
                # Software Engineer": permanent jobs for someone who has
                # finished the degree. Measured on the mail to 2026-11-13,
                # they were 20 of the 30 live `entry` rows, and the two he
                # had answered were both `not yet`. Filed as graduate work,
                # which is what they are. A junior title that ALSO names an
                # arrangement or a job a first-year can do ("Junior Workshop
                # Assistant", "Junior Draftsperson", "Junior ... (Casual)")
                # matched another entry word and is untouched.
                return RoleLevelResult(
                    GRADUATE, f'full-time junior role (title: "{hit}")')
            return RoleLevelResult(level, f'title: "{hit}"')

        # Only now fall back to the body, and only for the levels worth
        # rescuing: an ad titled "Mechanical Engineering - Summer 2027" whose
        # text says "12 week internship". A narrower lexicon than the title's
        # -- see _DESCRIPTION_DEFAULTS -- because prose says "casual dress
        # code" and means nothing about the role.
        for level in _DESCRIPTION_TRUSTED:
            hit = first_match(self.description_patterns.get(level, []), description)
            if hit:
                return RoleLevelResult(level, f'description: "{hit}"', from_title=False)

        return RoleLevelResult(UNCLEAR, "no student or seniority signal in the title")


def classify_job(job, classifier: RoleLevelClassifier) -> RoleLevelResult:
    return classifier.classify(job.title, job.description)
