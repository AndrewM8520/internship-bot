"""Ranking.

Factors come in two kinds, and the distinction is what stops missing data from
distorting the ranking:

CORE factors (eligibility, keyword fit, location, source) describe every job.
They are a weighted average, renormalised over whichever ones are applicable,
so a core factor with no data is dropped from both numerator and denominator
rather than scored as zero.

BONUS factors (recency, closing urgency, relocation, freshness, watchlist,
salary) are additive on top. Absent data contributes exactly nothing.

The split matters because pure renormalisation misbehaves on bonus-shaped
data: adding an applicable factor whose value is below the running average
*lowers* the total, so a listing that states its salary would score below an
identical listing that stated nothing. Volunteering information must never
cost a job rank.

Both halves exist because of what Adzuna does not return. It provides no
closing date at all, so closing_urgency -- the second-heaviest weight in
docs/plan.md s8.2 -- has no data on 100% of Phase 1 rows. As a bonus factor that
costs those rows nothing; as a plain weighted term scored zero it would put
every Adzuna row at a permanent 20-point deficit to every GradConnection row
once email sources arrive in Phase 4.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from src.models import Job
from src.surfacing import age_stretch, aged, days_unseen, listed_on
from src.textmatch import word_present as _word_present
from src.watchlist import matches as watchlist_match
from src.watchlist import names as watchlist_names


CORE = "core"
BONUS = "bonus"

#: Which half of the model each configured weight belongs to.
FACTOR_KINDS = {
    "eligibility": CORE,
    "keyword_fit": CORE,
    "location": CORE,
    "source": CORE,
    "closing_urgency": BONUS,
    "watchlist": BONUS,
    "salary": BONUS,
    # Additive, and the only factor that is routinely negative. A Sydney role
    # never pays it: it is inapplicable there, not zero.
    "relocation": BONUS,
    # Aging, for listings that state no deadline. Negative or nothing.
    "freshness": BONUS,
    # How recently it went up. Positive or nothing. Not the mirror of
    # freshness: that asks whether anyone still SEES the listing, this asks
    # how long it has been open.
    "recency": BONUS,
}


@dataclass
class Factor:
    name: str
    value: float          # 0..1 for core; may be negative for an expired bonus
    weight: float
    applicable: bool
    detail: str = ""
    #: keyword_fit only: the terms that helped, field words before
    #: role-type ones ("mechanical" says more than "intern"). For brief().
    words: tuple[str, ...] = ()

    @property
    def kind(self) -> str:
        return FACTOR_KINDS.get(self.name, CORE)

    @property
    def contribution(self) -> float:
        return self.value * self.weight if self.applicable else 0.0


@dataclass
class ScoreResult:
    score: float = 0.0        # 0..100
    reason: str = ""
    factors: list[Factor] = field(default_factory=list)
    points: dict[str, float] = field(default_factory=dict)

    @property
    def applicable(self) -> list[Factor]:
        return [f for f in self.factors if f.applicable]


class Scorer:
    def __init__(self, config, *, today: date | None = None):
        self.today = today or date.today()
        self.weights = config.get("scoring.weights", {}) or {}
        self.eligibility_values = config.get("scoring.eligibility_values", {}) or {}
        self.location_values = config.get("scoring.location_values", {}) or {}
        self.source_values = config.get("scoring.source_values", {}) or {}
        self.urgent_days = int(config.get("scoring.closing_urgency.urgent_days", 5))
        self.boost_days = int(config.get("scoring.closing_urgency.boost_days", 7))

        kw = config.get("keywords", {}) or {}
        self.kw_groups = [
            (kw.get("role_type", []) or [], float(kw.get("role_type_weight", 2.0))),
            (kw.get("discipline", []) or [], float(kw.get("discipline_weight", 1.0))),
            (kw.get("domain_bonus", []) or [], float(kw.get("domain_weight", 0.5))),
            (kw.get("negative", []) or [], float(kw.get("negative_weight", -3.0))),
        ]
        self.title_multiplier = float(kw.get("title_multiplier", 2.0))
        self.saturation = float(kw.get("saturation", 8.0))

        fresh = config.get("scoring.freshness", {}) or {}
        self.freshness_grace = int(fresh.get("grace_days", 14))
        self.freshness_steps = sorted(
            (int(days), float(value))
            for days, value in (fresh.get("steps", {}) or {}).items()
        )

        self.recency_steps = sorted(
            (int(days), float(value))
            for days, value in (config.get("scoring.recency.steps", {}) or {}).items()
        )

        # Internships age more slowly (DECIDED 2026-11-17): every day-count
        # in `recency` and `freshness` is this much longer for one.
        self.age_stretch = age_stretch(config)

        reloc = config.get("scoring.relocation", {}) or {}
        self.relocation_supported = float(reloc.get("supported_value", 1.0))
        self.relocation_unstated = float(reloc.get("unstated_value", -0.6))
        self.relocation_refused = float(reloc.get("refused_value", -1.0))

        # Via src/watchlist.py so this and src/relevance.py cannot drift apart,
        # and so an entry carrying a careers_url for Phase 9 still scores.
        self.watchlist = set(watchlist_names(config))

    # -- individual factors --------------------------------------------------

    def _eligibility(self, job: Job) -> Factor:
        value = self.eligibility_values.get(job.eligibility_verdict, 0.5)
        return Factor(
            "eligibility", value, self.weights.get("eligibility", 0.45), True,
            f"{job.eligibility_verdict}/{job.eligibility_confidence}",
        )

    def _closing_urgency(self, job: Job) -> Factor:
        """A bonus, not a penalty: only genuine urgency earns points, so a
        distant deadline scores the same as an unknown one and a missing date
        costs nothing. An already-closed listing is the exception -- it goes
        negative so it sinks, while still staying in the store as 2028 recon.
        """
        weight = self.weights.get("closing_urgency", 0.20)
        if job.closing_date is None:
            return Factor(
                "closing_urgency", 0.0, weight, False, "no closing date from this source"
            )
        days = (job.closing_date - self.today).days
        if days < 0:
            value, detail = -1.0, f"CLOSED {abs(days)}d ago"
        elif days <= self.urgent_days:
            value, detail = 1.0, f"closes in {days}d"
        elif days <= self.boost_days:
            value, detail = 0.85, f"closes in {days}d"
        elif days <= 14:
            value, detail = 0.5, f"closes in {days}d"
        elif days <= 30:
            value, detail = 0.2, f"closes in {days}d"
        else:
            value, detail = 0.0, f"closes in {days}d"
        return Factor("closing_urgency", value, weight, True, detail)

    def _keyword_fit(self, job: Job) -> Factor:
        title = (job.title or "").lower()
        body = (job.description or "").lower()
        raw = 0.0
        hits: list[str] = []
        role_words: list[str] = []
        field_words: list[str] = []
        for group, (terms, term_weight) in enumerate(self.kw_groups):
            for term in terms:
                t = term.lower()
                in_title = _word_present(t, title)
                in_body = _word_present(t, body)
                if not (in_title or in_body):
                    continue
                multiplier = self.title_multiplier if in_title else 1.0
                raw += term_weight * multiplier
                if term_weight > 0:
                    hits.append(term)
                    (role_words if group == 0 else field_words).append(term)
                else:
                    hits.append(f"-{term}")
        value = max(0.0, min(1.0, raw / self.saturation)) if self.saturation else 0.0
        return Factor(
            "keyword_fit", value, self.weights.get("keyword_fit", 0.15), True,
            ", ".join(hits[:4]) or "no keyword hits",
            words=tuple(field_words + role_words),
        )

    def _location(self, job: Job) -> Factor:
        value = self.location_values.get(job.location_bucket, 0.4)
        return Factor(
            "location", value, self.weights.get("location", 0.10), True,
            job.location_bucket,
        )

    def _relocation(self, job: Job) -> Factor:
        """Can I afford to be there? Separate from whether I want to be.

        docs/plan.md s12 records "interstate relocation: yes", and that was about
        WILLINGNESS. 659 of 876 stored rows are outside commuting range
        (measured 2026-08-14), and an unpaid interstate internship is a bill
        rather than an opportunity.

        This is its own factor rather than an adjustment inside `location`
        for two reasons. It is tunable without disturbing the Sydney >
        regional > interstate preference, which is a different judgement. And
        it is a BONUS, so it is additive: a flat +/- in points that does not
        get renormalised away. Folded into `location` at weight 0.10 the
        entire effect was under 5 points, which is not the answer I asked
        for.

          says it pays  -> a real boost; effectively it becomes affordable
          says nothing  -> a penalty (DECIDED 2026-08-13)
          says it won't -> the full penalty
          Sydney/NSW    -> not applicable, contributes exactly nothing

        Penalising silence is a deliberate departure from how this project
        treats missing data everywhere else -- an absent closing date costs
        nothing, an unstated year level stays `unknown`. I chose it with the
        trade-off stated: only 16 of 876 rows mention relocation at all and
        none of those had a complete description, so silence usually means
        the snippet ran out rather than that the employer will not pay. The
        cost is that a real interstate opportunity which simply did not say
        so ranks low.

        What keeps that honest is that it is a score, not a filter. Nothing is
        hidden, nothing is deleted, the row keeps its place in the sheet, and
        score_reason names the penalty -- so the ranking can be argued with
        rather than merely trusted.
        """
        from src.relocation import PROVIDED, REFUSED, UNASSESSABLE, needs_relocation

        weight = self.weights.get("relocation", 0.15)
        if (job.location_bucket or "") in UNASSESSABLE:
            return Factor("relocation", 0.0, weight, False,
                          "location not stated; relocation not assessed")
        if not needs_relocation(job.location_bucket):
            return Factor("relocation", 0.0, weight, False,
                          "commutable; relocation not required")

        support = job.relocation_support
        if support == PROVIDED:
            return Factor("relocation", self.relocation_supported, weight, True,
                          f"relocation support stated: {job.relocation_evidence}"[:80])
        if support == REFUSED:
            return Factor("relocation", self.relocation_refused, weight, True,
                          "relocation explicitly not provided")
        return Factor("relocation", self.relocation_unstated, weight, True,
                      "outside Sydney, no relocation support stated")

    def _freshness(self, job: Job) -> Factor:
        """How long since any source last reported it (DECIDED 2026-09-19).

        Applicable only to a listing with NO stated deadline. One with a
        future date is demonstrably open; one with a past date already pays
        the full closing_urgency penalty and must not pay twice. Either way,
        stating a deadline never costs rank -- the same rule that made
        closing_urgency a bonus in the first place.

        Inside the grace period it is inapplicable rather than zero-valued,
        so a fresh listing's reason is not padded with a factor that says
        nothing. adzuna.max_days_old is 7: an open listing legitimately goes
        unseen for a week or more, and that must cost it nothing.

        Stepped so that scores hold still between steps. `today` moves every
        run; a continuous decay would change every undated score every run.

        An internship's grace period and steps are `age_stretch` times
        longer, the same clock surfacing.is_stale hides it on.
        """
        weight = self.weights.get("freshness", 0.12)
        if job.closing_date is not None:
            return Factor("freshness", 0.0, weight, False,
                          "deadline stated; not aged")
        unseen = days_unseen(job, self.today)
        stretch = self.age_stretch
        if unseen is None or unseen <= aged(self.freshness_grace, job, stretch):
            return Factor("freshness", 0.0, weight, False, "seen recently")
        value = 0.0
        for days, step_value in self.freshness_steps:
            if unseen >= aged(days, job, stretch):
                value = step_value
        if value == 0.0:
            return Factor("freshness", 0.0, weight, False, "seen recently")
        return Factor("freshness", value, weight, True, f"not seen for {unseen}d")

    def _recency(self, job: Job) -> Factor:
        """Newly listed roles first (DECIDED 2026-11-13, my words: "it's
        better to apply when they just come out").

        Six weeks of my marks, read against what the emails had shown me:
        of 20 urgent alerts -- each a deadline inside five days -- I applied
        to 2 and skipped or deferred 16, and by then, as I put it, "the
        positions are usually filled". What I applied to, I had mostly
        been shown as NEW. So how long a listing has been up now earns more
        than how soon it closes.

        Dated from surfacing.listed_on. Stepped for the reason freshness is:
        so scores hold still between steps. Not applicable once the deadline
        has passed -- a closed listing is not news however recently it was
        posted -- or past the last step, where it simply says nothing.

        An internship's steps are `age_stretch` times longer (DECIDED
        2026-11-17): applications for a program stay open for weeks where a
        casual job is filled in days, so it is "new" for longer. The reason
        says so whenever that is what earned the points.
        """
        weight = self.weights.get("recency", 0.15)
        listed = listed_on(job)
        if listed is None or not self.recency_steps:
            return Factor("recency", 0.0, weight, False, "listing date unknown")
        if job.closing_date is not None and job.closing_date < self.today:
            return Factor("recency", 0.0, weight, False, "closed")
        age = max(0, (self.today - listed).days)
        for days, value in self.recency_steps:
            if age <= aged(days, job, self.age_stretch):
                detail = "listed today" if age == 0 else f"listed {age}d ago"
                if age > days:
                    detail += ", internships stay new longer"
                return Factor("recency", value, weight, value > 0, detail)
        return Factor("recency", 0.0, weight, False, f"listed {age}d ago")

    def is_watchlisted(self, company_norm: str) -> bool:
        # src/watchlist.py owns the matching as well as the list, so this and
        # src/relevance.py cannot answer it differently.
        return watchlist_match(company_norm, self.watchlist) is not None

    def _watchlist(self, job: Job) -> Factor:
        hit = self.is_watchlisted(job.company_norm)
        return Factor(
            "watchlist", 1.0 if hit else 0.0, self.weights.get("watchlist", 0.06), True,
            "watchlist employer" if hit else "not on watchlist",
        )

    def _salary(self, job: Job) -> Factor:
        weight = self.weights.get("salary", 0.02)
        if job.salary_min is None and job.salary_max is None:
            return Factor("salary", 0.0, weight, False, "no salary stated")
        if job.salary_is_estimated:
            # docs/plan.md s5: never rank an estimate as if it were stated.
            return Factor("salary", 0.0, weight, False, "salary is an Adzuna estimate")
        if job.salary_period == "hour":
            # Prosple states some rates hourly ("AUD 38 / hourly"). Scoring
            # that against the 100k annual scale reads a good rate as almost
            # nothing -- 38/100_000 -- which punishes the listing for being
            # specific. Annualising it would invent hours the employer never
            # stated, so the factor is simply not applicable: as a BONUS
            # factor that contributes exactly zero and distorts nothing, and
            # the figure still reaches the sheet.
            return Factor(
                "salary", 0.0, weight, False, "salary stated hourly, not comparable"
            )
        amount = job.salary_max or job.salary_min or 0.0
        return Factor(
            "salary", max(0.0, min(1.0, amount / 100_000)), weight, True,
            f"${amount:,.0f} stated",
        )

    def _source(self, job: Job) -> Factor:
        value = self.source_values.get(job.source, 0.4)
        return Factor("source", value, self.weights.get("source", 0.02), True, job.source)

    # -- the total -----------------------------------------------------------

    def score(self, job: Job) -> ScoreResult:
        factors = [
            self._eligibility(job),
            self._closing_urgency(job),
            self._keyword_fit(job),
            self._location(job),
            self._relocation(job),
            self._freshness(job),
            self._recency(job),
            self._watchlist(job),
            self._salary(job),
            self._source(job),
        ]
        core_scale = sum(
            f.weight for f in factors if f.kind == CORE
        )
        core_applicable = [f for f in factors if f.kind == CORE and f.applicable]
        core_weight = sum(f.weight for f in core_applicable)

        points: dict[str, float] = {}
        for f in factors:
            if not f.applicable:
                points[f.name] = 0.0
            elif f.kind == CORE:
                # Renormalised within the core half, then scaled to the share
                # of the 0-100 range the core factors own.
                points[f.name] = (
                    (f.contribution / core_weight * core_scale * 100) if core_weight else 0.0
                )
            else:
                points[f.name] = f.contribution * 100

        score = max(0.0, min(100.0, sum(points.values())))

        by_name = {f.name: f for f in factors}
        positives = sorted(
            ((name, pts) for name, pts in points.items() if pts > 0),
            key=lambda kv: kv[1], reverse=True,
        )
        reason = "; ".join(
            f"{name} {by_name[name].detail} ({pts:+.0f})" for name, pts in positives[:3]
        ) or "no positive signal"
        # Only the three biggest are named -- ten factors would be a
        # paragraph, not a reason -- but the rest are accounted for, so the
        # numbers shown add up to the number shown.
        if positives[3:]:
            rest = sum(pts for _name, pts in positives[3:])
            reason += f"; +{len(positives[3:])} smaller factor(s) ({rest:+.0f})"

        # Every penalty is named, and named FIRST. A score that lists only the
        # things that helped cannot be argued with -- the reader sees a low
        # number and no cause. This began as a special case for an expired
        # deadline; the relocation penalty is the second one, and generalising
        # means the third costs nothing.
        penalties = sorted(
            ((name, pts) for name, pts in points.items() if pts < 0),
            key=lambda kv: kv[1],
        )
        if penalties:
            reason = "; ".join(
                f"{by_name[name].detail} ({pts:+.0f})" for name, pts in penalties
            ) + f"; {reason}"

        # The clamp is part of the arithmetic, so it is part of the reason.
        # Without this the named contributions sum to something the score is
        # not, and the reader is left to guess which line is wrong.
        raw = sum(points.values())
        if raw > 100.0:
            reason += f" [capped at 100, raw {raw:.0f}]"
        elif raw < 0.0:
            reason += f" [floored at 0, raw {raw:.0f}]"

        return ScoreResult(
            score=round(score, 1), reason=reason, factors=factors, points=points
        )


    # -- the short reason, for a phone -----------------------------------------

    def brief(self, job: Job) -> str:
        """Why it scored what it did, in a few plain words, for the emails.

        score_reason is the full account and is too long for a phone
        (issue #4). This is every penalty, then the BRIEF_SIZE biggest
        helps: "new, mechanical" or "no paid move -9, closes Fri, Sydney".
        Penalties first and always, with their points, for the reason
        score_reason names them: a low score must have a visible cause.

        Eligibility is left out (BRIEF_OMITS). Measured on the digest of
        2026-09-26 it was the biggest factor on all 35 rows shown, at the
        same +22.5 every time, and the row's section heading or year label
        already says it. Named, it would crowd out what actually differs.
        """
        result = self.score(job)
        by_name = {f.name: f for f in result.factors}
        named = [(n, p) for n, p in result.points.items()
                 if p and n not in BRIEF_OMITS]
        penalties = sorted((np for np in named if np[1] < 0), key=lambda np: np[1])
        helps = sorted((np for np in named if np[1] > 0), key=lambda np: -np[1])
        words = [f"{self._plain(by_name[n], job)} {p:.0f}" for n, p in penalties]
        words += [self._plain(by_name[n], job) for n, _p in helps[:BRIEF_SIZE]]
        return ", ".join(w for w in words if w)

    def _plain(self, factor: Factor, job: Job) -> str:
        """One factor as I would say it. Only applicable factors get here."""
        name, value = factor.name, factor.value
        if name == "recency":
            return "new" if value >= NEW_VALUE else "recent"
        if name == "keyword_fit":
            return factor.words[0] if factor.words else "keywords"
        if name == "location":
            return PLACE_WORDS.get(job.location_bucket or "", "location")
        if name == "closing_urgency":
            if value < 0:
                return "closed"
            days = (job.closing_date - self.today).days
            if days == 0:
                return "closes today"
            if days < 7:
                return f"closes {job.closing_date:%a}"
            return f"closes {job.closing_date.day} {job.closing_date:%b}"
        if name == "relocation":
            from src.relocation import PROVIDED, REFUSED
            if job.relocation_support == PROVIDED:
                return "pays to move"
            if job.relocation_support == REFUSED:
                return "won't pay to move"
            return "no paid move"
        if name == "freshness":
            return factor.detail                  # "not seen for 30d"
        if name == "watchlist":
            return "watchlist"
        if name == "salary":
            return "pay stated"
        if name == "source":
            return f"via {job.source}"
        if name == "eligibility":
            return factor.detail
        return name


#: Factors brief() leaves out: the row already says them another way.
BRIEF_OMITS = frozenset({"eligibility"})
#: How many helping factors brief() names. Penalties are not counted.
BRIEF_SIZE = 2
#: A recency value at or above this is "new" (the 7-day step, +10.5, and
#: above); below it, "recent".
NEW_VALUE = 0.7
PLACE_WORDS = {
    "sydney_metro": "Sydney",
    "nsw_regional": "regional NSW",
    "national": "Australia-wide",
    "other_state": "interstate",
    "unknown": "place unknown",
    "offshore": "overseas",
}


def apply_scores(jobs: list[Job], scorer: Scorer) -> None:
    for job in jobs:
        result = scorer.score(job)
        job.score = result.score
        job.score_reason = result.reason


def rescore_store(store, scorer: Scorer) -> int:
    """Re-score every stored row against `scorer.today`. Returns rows changed.

    Scoring used to run only on the rows an ingest touched, which froze the
    two factors that depend on the date. Measured 2026-09-19: 76 rows still
    carried "closes in 0-7d (+20)" for a deadline that had passed, and 34 of
    the 50 best-scoring surfaced rows were closed. A score is a function of
    the listing AND today, so every reader re-runs it first -- the ingest, and
    also the digest and the sheet, so that a broken ingest cannot leave the
    Saturday email ranking on last week's dates.

    Only rows whose score or reason actually moved are written. Most do not
    (the freshness factor is stepped for exactly this reason), which keeps a
    sheet sync from rewriting every row.
    """
    changed = []
    for job in store.all_jobs():
        result = scorer.score(job)
        if result.score != job.score or result.reason != job.score_reason:
            changed.append((job.id, result.score, result.reason))
    store.update_scores(changed)
    return len(changed)
