from datetime import date

import pytest

from src.config import load_config
from src.models import Job
from src.score import Scorer

TODAY = date(2026, 8, 11)


@pytest.fixture(scope="module")
def scorer():
    return Scorer(load_config(), today=TODAY)


def mk(**kw) -> Job:
    base = dict(
        title="Engineering Intern",
        company="Arup",
        company_norm="arup",
        description="Mechatronics internship supporting CAD and prototyping work.",
        location_bucket="sydney_metro",
        source="adzuna",
        eligibility_verdict="open",
        eligibility_confidence="high",
    )
    base.update(kw)
    return Job(**base)


def test_missing_closing_date_is_dropped_not_scored_zero(scorer):
    """The Adzuna case: no closing date on any row."""
    result = scorer.score(mk(closing_date=None))
    urgency = next(f for f in result.factors if f.name == "closing_urgency")
    assert urgency.applicable is False
    assert urgency.contribution == 0.0
    assert result.points["closing_urgency"] == 0.0


def test_a_row_without_a_closing_date_is_not_penalised(scorer):
    """A job with no closing date must score exactly the same as an identical
    job whose deadline is merely far away. Otherwise every Adzuna row carries a
    permanent handicap against every GradConnection row in Phase 4.
    """
    no_date = scorer.score(mk(closing_date=None)).score
    far_off = scorer.score(mk(closing_date=date(2027, 6, 1))).score
    assert no_date == far_off


def test_volunteering_information_never_costs_rank(scorer):
    """A listing that states a salary must not fall below an identical listing
    that stated nothing -- the failure mode of naive renormalisation.
    """
    silent = scorer.score(mk()).score
    modest = scorer.score(mk(salary_min=45000, salary_max=45000,
                             salary_is_estimated=False)).score
    assert modest >= silent


def test_an_expired_listing_sinks_but_is_not_deleted(scorer):
    """docs/plan.md s8.2: a great role whose deadline passed is worth zero."""
    open_role = scorer.score(mk(closing_date=date(2026, 8, 20)))
    closed = scorer.score(mk(closing_date=date(2026, 7, 1)))
    assert closed.score < open_role.score
    assert "CLOSED" in closed.reason


def test_urgent_deadline_dominates(scorer):
    soon = scorer.score(mk(closing_date=date(2026, 8, 14))).score
    later = scorer.score(mk(closing_date=date(2026, 9, 30))).score
    assert soon > later


def test_eligibility_is_the_dominant_factor(scorer):
    ranked = [
        (v, scorer.score(mk(eligibility_verdict=v)).score)
        for v in ["open", "soft_penultimate", "unknown", "final_year",
                  "penultimate_only", "graduates_only"]
    ]
    scores = [s for _, s in ranked]
    assert scores == sorted(scores, reverse=True), ranked
    assert scores[0] - scores[-1] > 40, "eligibility should dominate the spread"


def test_estimated_salary_contributes_nothing(scorer):
    """docs/plan.md s5: never rank an estimate as if it were stated."""
    estimated = scorer.score(mk(salary_min=90000, salary_max=90000,
                                salary_is_estimated=True))
    factor = next(f for f in estimated.factors if f.name == "salary")
    assert factor.applicable is False
    assert "estimate" in factor.detail

    stated = scorer.score(mk(salary_min=90000, salary_max=90000,
                             salary_is_estimated=False))
    assert next(f for f in stated.factors if f.name == "salary").applicable is True
    assert stated.score > estimated.score


def test_hourly_rate_is_not_scored_as_an_annual_salary(scorer):
    """Prosple states some rates hourly ("AUD 38 / hourly"). Read as annual
    that is 38/100_000 -- a good rate scoring as though nothing was said, i.e.
    the listing punished for being specific. Annualising it would invent hours
    the employer never stated, so the factor is simply not applicable.
    """
    hourly = scorer.score(mk(salary_min=38, salary_max=None, salary_period="hour"))
    factor = next(f for f in hourly.factors if f.name == "salary")
    assert factor.applicable is False
    assert "hourly" in factor.detail

    silent = scorer.score(mk(salary_min=None, salary_max=None))
    assert hourly.score == silent.score, "a bonus factor must contribute zero"


def test_an_annual_salary_is_still_scored(scorer):
    annual = scorer.score(mk(salary_min=66000, salary_max=None, salary_period="year"))
    assert next(f for f in annual.factors if f.name == "salary").applicable is True


def test_an_unqualified_salary_keeps_its_old_behaviour(scorer):
    """"" is "the listing did not say", not "hourly" -- sources that state a
    bare figure must rank exactly as they did before salary_period existed.
    """
    unqualified = scorer.score(mk(salary_min=66000, salary_max=None))
    assert next(f for f in unqualified.factors if f.name == "salary").applicable is True


def test_unpaid_role_is_not_filtered_out(scorer):
    """docs/plan.md s12: unpaid internships are acceptable, so salary is a
    tiebreaker and never a gate.
    """
    unpaid = scorer.score(mk(salary_min=None, salary_max=None))
    assert unpaid.score > 50


def test_location_preference_without_zeroing_interstate(scorer):
    sydney = scorer.score(mk(location_bucket="sydney_metro")).score
    regional = scorer.score(mk(location_bucket="nsw_regional")).score
    interstate = scorer.score(mk(location_bucket="other_state")).score
    assert sydney > regional > interstate
    assert interstate > 40, "relocation is acceptable, so interstate must not sink to nothing"


def test_watchlist_employer_gets_a_boost(scorer):
    on = scorer.score(mk(company_norm="cochlear")).score
    off = scorer.score(mk(company_norm="some random shop")).score
    assert on > off


@pytest.mark.parametrize(
    "company_norm,expected",
    [
        ("cochlear", True),
        ("bae systems", True),
        ("transport for nsw", True),
        ("arup", True),
        ("boeing defence", True),
        ("random fabrication", False),
        ("", False),
    ],
)
def test_watchlist_matching(scorer, company_norm, expected):
    assert scorer.is_watchlisted(company_norm) is expected


def test_negative_keywords_pull_the_score_down(scorer):
    junior = scorer.score(mk(title="Junior Mechanical Engineer")).score
    senior = scorer.score(mk(title="Senior Principal Mechanical Engineer")).score
    assert junior > senior


def test_role_type_keywords_outrank_discipline_keywords(scorer):
    """For a first year, 'intern' matters more than 'mechanical'."""
    role = scorer.score(mk(title="Engineering Intern", description="general duties"))
    disc = scorer.score(mk(title="Mechanical Design", description="general duties"))
    role_kw = next(f for f in role.factors if f.name == "keyword_fit")
    disc_kw = next(f for f in disc.factors if f.name == "keyword_fit")
    assert role_kw.value > disc_kw.value


def test_score_reason_is_populated_and_auditable(scorer):
    result = scorer.score(mk())
    assert result.reason
    assert "eligibility" in result.reason
    # Three NAMED factors, plus at most one line accounting for the rest.
    # Eight factors spelled out is a paragraph, not a reason.
    named = [part for part in result.reason.split(";") if "smaller factor" not in part]
    assert len(named) <= 3, "keep it to three named factors"


def test_the_numbers_in_the_reason_add_up_to_the_score(scorer):
    """Only the top three positives are named, which used to mean the stated
    contributions summed to something other than the stated score, with no
    hint that anything was missing."""
    result = scorer.score(mk(
        eligibility_verdict="open", location_bucket="sydney_metro",
        company_norm="cochlear", salary_min=80000, salary_is_estimated=False,
        title="Mechatronics Engineering Intern",
    ))
    stated = sum(float(part.rsplit("(", 1)[1].split(")")[0])
                 for part in result.reason.split("; ") if part.endswith(")"))
    assert stated == pytest.approx(result.score, abs=1.0)


def test_a_clamped_score_says_so(scorer):
    """The clamp is part of the arithmetic, so it is part of the reason --
    otherwise the named lines sum to something the score is not and the
    reader is left guessing which line is wrong."""
    capped = scorer.score(mk(
        eligibility_verdict="open", location_bucket="sydney_metro",
        company_norm="cochlear", closing_date=date(2026, 8, 12),
        salary_min=120000, salary_is_estimated=False,
        title="Mechatronics Engineering Intern",
        description="robotics automation CAD solidworks matlab prototyping",
    ))
    if capped.score == 100.0:
        assert "capped at 100" in capped.reason


def test_score_is_bounded(scorer):
    best = scorer.score(mk(
        eligibility_verdict="open", location_bucket="sydney_metro",
        company_norm="cochlear", closing_date=date(2026, 8, 12),
        salary_min=120000, salary_is_estimated=False,
        title="Mechatronics Engineering Intern",
        description="robotics automation CAD solidworks matlab prototyping",
    ))
    worst = scorer.score(mk(
        eligibility_verdict="graduates_only", location_bucket="other_state",
        company_norm="nobody", title="Senior Principal Engineer",
        description="10 years experience chartered",
    ))
    assert 0.0 <= worst.score <= best.score <= 100.0


# -- freshness, and scores that stay current ----------------------------------

def _fresh(scorer, **kw):
    return next(f for f in scorer.score(mk(**kw)).factors if f.name == "freshness")


def test_a_recently_seen_listing_is_not_aged(scorer):
    """adzuna.max_days_old is 7, so an open listing legitimately goes unseen
    for a week or more. Inside the grace period that must cost nothing."""
    from datetime import timedelta

    for days in (0, 7, 14, 20):
        factor = _fresh(scorer, last_seen=TODAY - timedelta(days=days))
        assert factor.applicable is False, days


def test_an_undated_listing_sinks_in_steps_the_longer_it_goes_unseen(scorer):
    from datetime import timedelta

    scores = [
        scorer.score(mk(last_seen=TODAY - timedelta(days=d))).score
        for d in (0, 21, 28, 35, 45)
    ]
    assert scores == sorted(scores, reverse=True)
    assert len(set(scores)) == 5
    # Stepped: between steps the score holds still, so a nightly rescore does
    # not rewrite every undated row.
    a = scorer.score(mk(last_seen=TODAY - timedelta(days=22))).score
    b = scorer.score(mk(last_seen=TODAY - timedelta(days=27))).score
    assert a == b


def test_freshness_is_named_in_the_reason(scorer):
    from datetime import timedelta

    reason = scorer.score(mk(last_seen=TODAY - timedelta(days=30))).reason
    assert "not seen for 30d" in reason


def test_a_stated_deadline_is_never_aged(scorer):
    """A future date proves it is open; a past one already pays the full
    closing_urgency penalty and must not pay twice."""
    from datetime import timedelta

    old = TODAY - timedelta(days=40)
    assert _fresh(scorer, last_seen=old, closing_date=date(2026, 12, 1)).applicable is False
    assert _fresh(scorer, last_seen=old, closing_date=date(2026, 7, 1)).applicable is False


def test_stating_a_deadline_never_costs_rank_even_when_old(scorer):
    from datetime import timedelta

    old = TODAY - timedelta(days=40)
    silent = scorer.score(mk(last_seen=old)).score
    stated = scorer.score(mk(last_seen=old, closing_date=date(2027, 6, 1))).score
    assert stated >= silent


def test_rescore_store_refreshes_a_frozen_deadline(tmp_path):
    """The bug: scores were computed only for rows an ingest touched, so
    "closes in 3d (+20)" outlived the deadline by weeks."""
    from datetime import timedelta

    from src.score import apply_scores, rescore_store
    from src.store import Store

    config = load_config()
    store = Store(tmp_path / "rescore.db")
    try:
        # First seen a month ago, so recency says nothing and the deadline
        # is one of the three factors the reason names.
        job = mk(closing_date=TODAY + timedelta(days=3),
                 first_seen=TODAY - timedelta(days=30),
                 last_seen=TODAY, source_ids="adzuna:1")
        apply_scores([job], Scorer(config, today=TODAY))
        store.insert(job)
        assert "closes in 3d" in store.get(job.id).score_reason

        later = TODAY + timedelta(days=10)
        assert rescore_store(store, Scorer(config, today=later)) == 1
        after = store.get(job.id)
        assert "CLOSED 7d ago" in after.score_reason
        assert "closes in" not in after.score_reason
        assert after.score < job.score
        # Nothing moved, so nothing is written the second time.
        assert rescore_store(store, Scorer(config, today=later)) == 0
    finally:
        store.close()


def test_an_unparseable_location_is_not_penalised_as_outside_sydney(scorer):
    """The reason used to read "outside Sydney, no relocation support stated"
    for a listing whose location nobody could read."""
    result = scorer.score(mk(location_bucket="unknown"))
    relocation = next(f for f in result.factors if f.name == "relocation")
    assert relocation.applicable is False
    assert "outside Sydney" not in result.reason
    known = scorer.score(mk(location_bucket="other_state"))
    assert "outside Sydney" in known.reason          # the decision still stands


# -- recency: new listings first (2026-11-13) ---------------------------------

def _recency(scorer, **kw):
    return next(f for f in scorer.score(mk(**kw)).factors if f.name == "recency")


def _days_ago(n):
    from datetime import timedelta
    return TODAY - timedelta(days=n)


@pytest.mark.parametrize("age,points", [(0, 15), (3, 15), (4, 10.5), (7, 10.5),
                                        (8, 6), (14, 6), (21, 2.25), (22, 0)])
def test_recency_steps_down_and_then_says_nothing(scorer, age, points):
    result = scorer.score(mk(first_seen=_days_ago(age), last_seen=TODAY))
    assert result.points["recency"] == pytest.approx(points)


def test_a_new_listing_outranks_the_same_listing_closing_this_week(scorer):
    """My point: by the time a deadline is days away the place is usually
    filled. Found this week beats closes this week."""
    from datetime import timedelta
    fresh = scorer.score(mk(first_seen=TODAY, last_seen=TODAY))
    closing = scorer.score(mk(first_seen=_days_ago(40), last_seen=TODAY,
                              closing_date=TODAY + timedelta(days=3)))
    assert fresh.score > closing.score
    assert "recency listed today (+15)" in fresh.reason


def test_recency_dates_from_the_earlier_of_posted_and_first_seen(scorer):
    """Seek's "Posted on" in a "jobs you may have missed" block is older than
    first sight and is the truth. An alert's posted date is the day it was
    SENT, and moves forward with every repeat -- it must never make a
    month-old listing new again."""
    old_post = _recency(scorer, first_seen=TODAY, posted_date=_days_ago(30))
    assert old_post.applicable is False
    repeat_alert = _recency(scorer, first_seen=_days_ago(30), posted_date=TODAY)
    assert repeat_alert.applicable is False


def test_a_reopened_position_is_as_new_as_its_round(scorer):
    factor = _recency(scorer, first_seen=_days_ago(300), posted_date=_days_ago(300),
                      round_started=_days_ago(2))
    assert (factor.applicable, factor.value) == (True, 1.0)


def test_a_closed_listing_earns_no_recency(scorer):
    factor = _recency(scorer, first_seen=TODAY, closing_date=_days_ago(1))
    assert factor.applicable is False


# -- the short reason the emails show (issue #4) ------------------------------

def test_brief_names_the_field_word_not_the_role_word(scorer):
    # "intern" is on every internship; "mechatronics" is what differs.
    brief = scorer.brief(mk(first_seen=TODAY))
    assert set(brief.split(", ")) == {"new", "mechatronics"}


def test_brief_leaves_eligibility_out(scorer):
    # The biggest factor on every row, and the section or row label says it.
    for verdict in ("open", "unknown"):
        brief = scorer.brief(mk(eligibility_verdict=verdict))
        assert "open" not in brief and "unknown" not in brief


def test_brief_names_at_most_two_helps(scorer):
    job = mk(first_seen=TODAY, closing_date=date(2026, 8, 13), company_norm="arup")
    assert len(scorer.brief(job).split(", ")) == 2


def test_every_penalty_comes_first_with_its_points(scorer):
    # A low score must always have a visible cause (score_reason's rule).
    job = mk(location_bucket="other_state", closing_date=date(2026, 8, 1))
    parts = scorer.brief(job).split(", ")
    assert parts[0].startswith("closed -") and parts[1].startswith("no paid move -")
    assert len(parts) == 4                       # two penalties, then two helps


def test_a_paid_move_is_said_plainly():
    # Worth only +4 in config.yaml, so rarely one of the two named; tilted
    # here so it is.
    from src.config import Config
    scorer = Scorer(Config({"scoring": {"weights": {"relocation": 1.0},
                                        "relocation": {"supported_value": 1.0}}}),
                    today=TODAY)
    job = mk(location_bucket="other_state", relocation_support="provided")
    assert "pays to move" in scorer.brief(job)


@pytest.mark.parametrize("days, words", [
    (0, "closes today"),
    (3, "closes Fri"),                           # TODAY is a Tuesday
    (10, "closes 21 Aug"),
])
def test_a_deadline_is_said_as_a_day(days, words):
    # Weights tilted so the deadline is always one of the two named.
    from src.config import Config
    scorer = Scorer(Config({"scoring": {"weights": {"closing_urgency": 1.0}}}),
                    today=TODAY)
    job = mk(closing_date=date.fromordinal(TODAY.toordinal() + days))
    assert words in scorer.brief(job)
