"""Can I actually afford to take it?

docs/plan.md s12 says "interstate relocation: yes", which was about willingness.
This is about affordability: 551 of 731 stored rows are outside commuting
range, and an unpaid interstate internship is a bill rather than an
opportunity.
"""

from __future__ import annotations

from datetime import date

import pytest

from src.config import Config
from src.models import Job
from src.relocation import (
    PROVIDED,
    REFUSED,
    UNCLEAR,
    RelocationClassifier,
    classify_job,
    needs_relocation,
)
from src.score import Scorer


@pytest.fixture
def classify():
    c = RelocationClassifier()
    return lambda title, description="": c.classify(title, description).level


class TestSignals:
    @pytest.mark.parametrize("text", [
        "Relocation assistance is available for the right candidate",
        "We will cover your relocation costs",
        "Accommodation provided on site",
        "Subsidised accommodation for all vacation students",
        "Free housing and meals",
        "Flights provided to and from site",
        "This is a fly-in fly-out position",
        "FIFO 8:6 roster from Perth",
        "living-away-from-home allowance applies",
        "LAFHA is payable",
        "Camp accommodation and paid flights",
        "Visa sponsorship available",
    ])
    def test_stated_support_is_found(self, classify, text):
        assert classify("Engineering Intern", text) == PROVIDED

    @pytest.mark.parametrize("text", [
        "No relocation assistance is offered",
        "Relocation costs are not covered",
        "Accommodation is at your own expense",
        "You must arrange your own accommodation",
        "We are unable to offer visa sponsorship",
        "Not offering visa sponsorship for this role",
        # Found live: three stored rows had classified `provided` on these.
        "Visa sponsorship is not available for this role",
        "This position does not offer visa sponsorship.",
        "We do not provide visa sponsorship or relocation assistance",
        "This is not a FIFO role; the team is Perth-based",
        "Sponsorship is not offered.",
        "We cannot sponsor visas for this position",
        "A non-FIFO position based in Kalgoorlie",
        "We don't cover relocation costs",
    ])
    def test_a_refusal_is_not_read_as_support(self, classify, text):
        """Every one of these contains a positive signal by construction --
        "no relocation assistance" contains "relocation assistance". Negators
        are checked first for exactly this reason.

        A refusal the negators miss does not fall back to `unclear`: it falls
        through to the signals and comes out `provided`, up to 19 points in
        the wrong direction on the one question the module exists to answer.
        So the gap and the false positive are the same bug."""
        assert classify("Engineering Intern", text) == REFUSED

    def test_silence_is_unclear_not_refusal(self, classify):
        """Only 14 of 731 stored rows mention relocation at all, and none had
        a complete description. Silence means the text ran out."""
        assert classify("Engineering Intern", "Join our team in Perth.") == UNCLEAR

    def test_no_text_at_all_is_unclear(self, classify):
        assert classify("", "") == UNCLEAR


class TestFalsePositives:
    """A wrong `provided` promotes a role I cannot afford to take, which is
    the exact error this module exists to prevent."""

    def test_warehousing_does_not_match_housing(self, classify):
        assert classify("Senior Project Manager - Automated Warehousing") == UNCLEAR

    def test_campaign_does_not_match_camp(self, classify):
        assert classify("Marketing Intern", "Run our campaign strategy") == UNCLEAR

    def test_relocating_a_factory_is_not_relocating_me(self, classify):
        assert classify("Engineer", "The project relocates production to Wagga") \
            == UNCLEAR

    def test_a_bare_visa_sponsorship_mention_is_not_a_promise(self, classify):
        """"visa sponsorship" is the phrase an ad uses to say BOTH things, so
        on its own it reports only that the subject came up. The
        accommodation and flights signals have always required the positive
        word; this one does now too."""
        assert classify("Intern", "Visa sponsorship requirements apply") == UNCLEAR
        assert classify("Intern", "Please state your visa sponsorship needs") == UNCLEAR

    def test_the_positive_forms_still_read_as_support(self, classify):
        for text in ("Visa sponsorship available",
                     "Visa sponsorship is offered for the right candidate",
                     "We offer visa sponsorship",
                     "We will sponsor your visa"):
            assert classify("Intern", text) == PROVIDED, text

    def test_the_evidence_is_the_phrase_that_matched(self):
        result = RelocationClassifier().classify("Intern", "FIFO roster, 2:1")
        assert result.level == PROVIDED
        assert "fifo" in result.evidence.lower()


class TestNeedsRelocation:
    @pytest.mark.parametrize("bucket,needed", [
        ("sydney_metro", False),
        ("nsw_regional", False),
        ("other_state", True),
        ("national", True),
        # Changed 2026-09-19. "Could not parse the location" is not "outside
        # Sydney": 19 surfaced rows paid the silence penalty under a reason
        # that asserted something nobody knew. The silence decision itself
        # (design notes, 2026-08-13) is about roles KNOWN to be out of range.
        ("unknown", False),
        ("", False),
        ("offshore", True),
    ])
    def test_only_out_of_range_roles_have_to_answer(self, bucket, needed):
        assert needs_relocation(bucket) is needed


def _job(**kw) -> Job:
    base = dict(
        title="Engineering Intern", company="Arup", location="Perth",
        location_bucket="other_state", eligibility_verdict="unknown",
        eligibility_confidence="low", role_level="student", relevance="relevant",
        first_seen=date(2026, 8, 1), last_seen=date(2026, 8, 1),
    )
    base.update(kw)
    return Job(**base)


def _scorer() -> Scorer:
    return Scorer(Config({
        "scoring": {
            "weights": {"location": 0.10, "relocation": 0.15},
            "location_values": {"sydney_metro": 1.00, "nsw_regional": 0.60,
                                "national": 0.50, "unknown": 0.40,
                                "other_state": 0.35},
            "relocation": {"supported_value": 0.25, "unstated_value": -0.6,
                           "refused_value": -1.0},
            "eligibility_values": {"unknown": 0.5},
        },
        "keywords": {}, "watchlist": {},
    }), today=date(2026, 8, 13))


def _factor(job: Job, name: str = "relocation"):
    return next(f for f in _scorer().score(job).factors if f.name == name)


class TestScoring:
    def test_a_sydney_role_never_answers_the_question(self):
        """Commutable, so the factor is INAPPLICABLE rather than zero -- it
        must not quietly cost a Sydney role anything."""
        factor = _factor(_job(location_bucket="sydney_metro"))
        assert factor.applicable is False
        assert factor.contribution == 0.0

    def test_stated_support_removes_the_penalty_without_beating_sydney(self):
        """Support makes Perth affordable; it does not make it better than
        home. At supported_value 1.0 a FIFO role outscored the identical
        Sydney one, which is the wrong answer -- I still have to move."""
        factor = _factor(_job(relocation_support=PROVIDED))
        assert factor.applicable and factor.value > 0
        assert "relocation support stated" in factor.detail

    def test_silence_is_penalised(self):
        factor = _factor(_job(relocation_support=UNCLEAR))
        assert factor.value == -0.6
        assert "no relocation support stated" in factor.detail

    def test_a_refusal_is_penalised_hardest(self):
        assert _factor(_job(relocation_support=REFUSED)).value == -1.0

    def test_the_ordering_is_sydney_then_paid_then_silent_then_refused(self):
        def total(**kw):
            return _scorer().score(_job(**kw)).score

        sydney = total(location_bucket="sydney_metro")
        paid = total(relocation_support=PROVIDED)
        silent = total(relocation_support=UNCLEAR)
        refused = total(relocation_support=REFUSED)
        assert sydney > paid > silent > refused

    def test_the_penalty_is_worth_more_than_five_points(self):
        """The reason this is its own BONUS factor. Folded into `location` at
        weight 0.10 and renormalised, the entire effect came to under 5
        points, which changes no decision."""
        paid = _scorer().score(_job(relocation_support=PROVIDED)).score
        silent = _scorer().score(_job(relocation_support=UNCLEAR)).score
        assert paid - silent >= 10

    def test_it_sinks_but_never_below_zero(self):
        """A score, not a filter. The row stays in the sheet and stays
        rankable -- nothing is hidden and nothing is deleted."""
        for support in (UNCLEAR, REFUSED):
            assert _scorer().score(_job(relocation_support=support)).score >= 0

    def test_the_reason_says_why_it_sank(self):
        """Auditability: the ranking has to be arguable, not just trusted."""
        job = _job(relocation_support=UNCLEAR)
        assert "no relocation support stated" in _scorer().score(job).reason


class TestPipelineIntegration:
    def test_classify_job_reads_title_and_description(self):
        job = _job(description="Flights provided from Perth")
        result = classify_job(job, RelocationClassifier())
        assert result.level == PROVIDED

    def test_config_patterns_extend_the_defaults(self):
        """Additive, not a replacement -- a project-specific phrase must not
        silently drop FIFO."""
        config = Config({"relocation": {"signals": [r"mine site transport"]}})
        c = RelocationClassifier(config)
        assert c.classify("Intern", "mine site transport included").level == PROVIDED
        assert c.classify("Intern", "FIFO roster").level == PROVIDED

    def test_the_store_backfills_existing_rows(self, tmp_path):
        from src.store import Store

        store = Store(tmp_path / "jobs.db")
        store.insert(_job(source_ids="a:1", description="Accommodation provided"))
        store.insert(_job(source_ids="a:2", description="Join us in Perth"))
        store.conn.commit()

        assert store.backfill_relocation(RelocationClassifier()) == 2
        levels = {j.source_ids: j.relocation_support for j in store.all_jobs()}
        assert levels == {"a:1": PROVIDED, "a:2": UNCLEAR}
        # Idempotent: a second pass finds nothing left to do.
        assert store.backfill_relocation(RelocationClassifier()) == 0
        store.close()
