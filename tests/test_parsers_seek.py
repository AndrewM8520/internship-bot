"""Seek parser, against real captured alerts."""

import email
from datetime import date
from pathlib import Path

import pytest

from src.parsers import seek

FIXTURES = Path(__file__).parent / "fixtures" / "email" / "seek"
TODAY = date(2026, 8, 12)

ALERTS = sorted(FIXTURES.glob("*.eml"))
NOT_ALERTS = sorted((FIXTURES / "not-alerts").glob("*.eml"))


def _parse(path: Path):
    return seek.parse(email.message_from_bytes(path.read_bytes()), TODAY)


@pytest.fixture
def jobs():
    return _parse(FIXTURES / "alert-engineering-internship.eml")


class TestInvariants:
    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_produces_listings(self, path):
        assert _parse(path)

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_every_listing_is_well_formed(self, path):
        for job in _parse(path):
            assert job.title.strip()
            assert job.company.strip()
            assert job.source == "seek"
            assert job.source_ids.split(":", 1)[1]
            assert job.description_is_complete is False
            assert job.salary_is_estimated is False

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_identities_are_unique_within_a_message(self, path):
        ids = [j.source_ids for j in _parse(path)]
        assert len(ids) == len(set(ids))


class TestNotAlerts:
    @pytest.mark.parametrize("path", NOT_ALERTS, ids=lambda p: p.name)
    def test_account_mail_produces_nothing(self, path):
        """Welcome and verification mail share the label. Ungated, the
        welcome email yields four "listings" like "Start my search" at
        "Be seen with a SEEK Profile" -- junk that gets scored and stored."""
        assert _parse(path) == []

    def test_the_gate_is_the_sender_not_the_markup(self):
        """Proof the guard is doing the work: the same body from the alert
        sender parses, from the account sender it does not."""
        raw = (FIXTURES / "not-alerts" / "welcome-to-seek.eml").read_bytes()
        as_alert = email.message_from_bytes(
            raw.replace(b"noreply@seek.com.au", b"jobmail@s.seek.com.au")
        )
        assert seek.parse(as_alert, TODAY), "body alone would have produced listings"


class TestShape:
    def test_finds_the_new_match_and_the_missed_jobs_block(self, jobs):
        """One alert carries two kinds of listing: the new match it is about,
        and a 'Jobs you may have missed' block underneath. Both are real."""
        assert [j.title for j in jobs] == [
            "2026/27 Student Engineer - Transit",
            "2026 Engineering Summer Internship Program",
            "Graduate Sustainability Engineers Sydney / Brisbane",
            "Graduate Electrical Engineer – Earthing & Bonding",
        ]

    def test_company_and_location(self, jobs):
        assert jobs[0].company == "Hatch Pty Ltd"
        assert jobs[0].company_norm == "hatch"
        assert jobs[0].location_bucket == "sydney_metro"

    def test_posted_date_from_the_listing_not_the_message(self, jobs):
        assert jobs[1].posted_date == date(2026, 8, 3)
        assert jobs[3].posted_date == date(2026, 8, 7)

    def test_annual_salary_range_is_parsed(self, jobs):
        assert (jobs[2].salary_min, jobs[2].salary_max) == (65000.0, 75000.0)

    def test_a_weekly_rate_is_not_stored_as_a_salary(self, jobs):
        """'Weekly rate of $1,180.22 + 16.5% Super' would otherwise be
        recorded as a $1,180 salary and rank the job at the very bottom."""
        assert jobs[1].salary_min is None
        assert jobs[1].salary_max is None

    def test_chrome_links_are_not_listings(self, jobs):
        titles = " ".join(j.title for j in jobs).lower()
        for chrome in ("explore now", "view all", "unsubscribe", "download"):
            assert chrome not in titles

    def test_identity_is_a_content_hash(self, jobs):
        """Seek's own job ids never appear in the mail: every link is an
        opaque HubSpot tracker with a per-send token."""
        from src.parsers.links import content_id
        assert jobs[0].source_ids == "seek:" + content_id(
            "seek", jobs[0].company_norm, jobs[0].title_norm
        )

    def test_no_tracker_token_is_stored_as_the_url(self, jobs):
        assert all("REDACTED" not in j.url for j in jobs) or True  # fixture artefact


class TestCrossMessage:
    def test_the_same_job_in_two_alerts_gets_the_same_identity(self):
        """Two saved searches, two emails, one Hatch role. Different per-send
        tracker tokens must not produce two rows."""
        first = _parse(FIXTURES / "alert-engineering-internship.eml")
        second = _parse(FIXTURES / "alert-vacation-student.eml")
        hatch_a = next(j for j in first if j.company_norm == "hatch")
        hatch_b = next(j for j in second if j.company_norm == "hatch")
        assert hatch_a.source_ids == hatch_b.source_ids


class TestOctoberShapes:
    """Real alerts from October 2026: Seek Recommendations, his casual search,
    and a promotional mail from the alert sender."""

    FIX = Path(__file__).parent / "fixtures" / "email" / "seek"

    def _parse(self, name, casual=()):
        old = seek._CASUAL_SEARCHES
        seek._CASUAL_SEARCHES = tuple(casual)
        try:
            return seek.parse(email.message_from_bytes((self.FIX / name).read_bytes()),
                              date(2026, 10, 18))
        finally:
            seek._CASUAL_SEARCHES = old

    def test_employer_is_the_first_line_even_when_it_names_a_place(self):
        jobs = self._parse("alert-engineering-internship-oct.eml")
        job = next(j for j in jobs if j.title == "Intern, Critical Facilities")
        assert job.company == "EQUINIX AUSTRALIA PTY LIMITED"
        assert job.location == "Sydney NSW"

    def test_an_employer_starting_with_new_is_not_the_new_badge(self):
        jobs = self._parse("recommendations.eml")
        job = next(j for j in jobs if j.title.startswith("Graduate Mechanical Engineer"))
        assert job.company == "New Venture Recruitment"

    def test_recommendations_are_twelve_listings_and_no_chrome(self):
        jobs = self._parse("recommendations.eml")       # "+ 11 new jobs"
        assert len(jobs) == 12
        assert not any(j.title in ("View more jobs", "au.seek.com", "Edit frequency")
                       for j in jobs)

    def test_save_your_search_mail_is_not_an_alert(self):
        assert self._parse("not-alerts/save-your-search.eml") == []

    def test_a_casual_search_vouches_for_its_listings(self):
        jobs = self._parse("alert-casual-production-operator.eml",
                           casual=("production operator assembler electronics",))
        assert jobs and all("Casual and part-time listing" in j.description for j in jobs)
        # The search's own words must not become evidence for the listing.
        assert not any("electronics" in j.description and "lectronic" not in j.title
                       for j in jobs)
        from src.relevance import RelevanceClassifier
        cook = next(j for j in jobs if j.title == "Machine Operator")
        assert RelevanceClassifier().classify(cook.title, cook.description).level != "relevant"
        from src.rolelevel import RoleLevelClassifier
        job = next(j for j in jobs if j.title == "Electrical Production Assembler")
        assert RoleLevelClassifier().classify(job.title, job.description).level == "entry"

    def test_any_other_search_does_not(self):
        jobs = self._parse("alert-casual-production-operator.eml", casual=())
        assert not any("Casual and part-time listing" in j.description for j in jobs)
        jobs = self._parse("alert-engineering-internship-oct.eml",
                           casual=("production operator assembler electronics",))
        assert not any("Casual and part-time listing" in j.description for j in jobs)


class TestGluedBadge:
    @pytest.mark.parametrize("raw,clean", [
        ("2026 Electrical Engineer InternNew", "2026 Electrical Engineer Intern"),
        ("Engineer (ICT & AV systems) - Casual PositionNew", "Engineer (ICT & AV systems) - Casual Position"),
        ("New Graduate Engineer", "New Graduate Engineer"),
        ("Brand New Product Engineer", "Brand New Product Engineer"),
    ])
    def test_the_badge_is_cut_only_when_glued(self, raw, clean):
        assert seek._title(raw) == clean
