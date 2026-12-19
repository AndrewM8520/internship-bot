"""Prosple parser, against real captured mail.

The source that finally gives this project closing dates in volume, and the
only one whose alerts cannot be recognised by who sent them or what the
subject says -- so the "not an alert" half of this file is doing as much work
as the "is an alert" half.
"""

import email
from datetime import date
from pathlib import Path

import pytest

from src.parsers import prosple

FIXTURES = Path(__file__).parent / "fixtures" / "email" / "prosple"
TODAY = date(2026, 8, 14)

ALERTS = sorted(FIXTURES.glob("*.eml"))
NOT_ALERTS = sorted((FIXTURES / "not-alerts").glob("*.eml"))


def _parse(path: Path):
    return prosple.parse(email.message_from_bytes(path.read_bytes()), TODAY)


@pytest.fixture
def jobs():
    return _parse(FIXTURES / "00000006.eml")


class TestInvariants:
    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_produces_listings(self, path):
        assert _parse(path)

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_every_listing_is_well_formed(self, path):
        for job in _parse(path):
            assert job.title.strip()
            assert job.company.strip()
            assert job.source == "prosple"
            assert job.description_is_complete is False

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_identity_is_the_job_slug_not_a_content_hash(self, path):
        """Prosple links carry a real per-job slug once the customer.io
        wrapper is decoded. A content hash here (`h…`) would mean the unwrap
        silently failed and dedup stage 1 had stopped working."""
        for job in _parse(path):
            native = job.source_ids.split(":", 1)[1]
            assert not native.startswith("h"), f"{job.title}: fell back to a hash"
            assert "-" in native or native.isalnum()

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_subscriber_token_is_stored(self, path):
        """`email_id` is the SUBSCRIBER's id and it rides inside the base64
        customer.io wrapper. It must not reach jobs.db, and from there the
        Google Sheet."""
        for job in _parse(path):
            assert job.url.startswith("https://au.prosple.com/")
            for token in ("customeriomail", "email_id", "utm_", "e/c/"):
                assert token not in job.url

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_identities_are_unique_within_a_message(self, path):
        ids = [j.source_ids for j in _parse(path)]
        assert len(ids) == len(set(ids))

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_footer_leaks_into_a_listing(self, path):
        """The last listing's block runs to the end of the document."""
        for job in _parse(path):
            blob = f"{job.title} {job.company} {job.location}".lower()
            for chrome in ("copyright", "unsubscribe", "privacy policy",
                           "more internships", "we help you"):
                assert chrome not in blob


class TestShape:
    def test_employer_title_location_split(self, jobs):
        """Prosple renders the employer ABOVE the title, the reverse of
        GradConnection."""
        first = jobs[0]
        assert first.company == "Rheinmetall"
        assert first.title == "Mechanical Engineering Summer Internship"
        assert first.location == "Brisbane, Melbourne (Hybrid)"

    def test_closing_date_is_captured(self, jobs):
        """The whole point of this source: 20 rows in the store had a closing
        date before it existed."""
        assert all(j.closing_date == date(2026, 8, 16) for j in jobs)

    def test_a_listing_with_no_location_does_not_steal_the_salary_line(self, jobs):
        """Shell states no location. Matching fields by position rather than
        by shape would read "AUD 70,000 / Year" as the location."""
        shell = next(j for j in jobs if j.company == "Shell Australia")
        assert shell.location == ""
        assert shell.salary_min == 70000.0
        assert shell.closing_date == date(2026, 8, 16)

    def test_annual_salary(self, jobs):
        rheinmetall = jobs[0]
        assert rheinmetall.salary_min == 66000.0
        assert rheinmetall.salary_period == "year"
        assert rheinmetall.salary_is_estimated is False

    def test_hourly_salary_is_marked_as_hourly(self, jobs):
        """`AUD 38 / hourly` stored as a bare 38 would be scored against a
        100k annual scale -- see src/score.py."""
        hourly = next(j for j in jobs if j.salary_period == "hour")
        assert hourly.salary_min == 38.0

    def test_a_salary_range_keeps_both_ends(self):
        arup = next(
            j for j in _parse(FIXTURES / "00000004.eml")
            if j.company == "Arup Australia"
        )
        assert (arup.salary_min, arup.salary_max) == (34.0, 35.0)
        assert arup.salary_period == "hour"

    def test_multi_state_location_is_national(self, jobs):
        """"SA, WA, NSW, QLD, VIC" is not an NSW regional job."""
        wsp = next(j for j in jobs if j.location == "SA, WA, NSW, QLD, VIC")
        assert wsp.location_bucket == "national"

    def test_a_bot_walled_watchlist_employer_arrives_anyway(self, jobs):
        """WSP is on the watchlist and answers Phase 9's careers-page check
        with a bot wall. Its listings reach the store through this source."""
        assert any(j.company == "WSP Australia" for j in jobs)

    def test_two_deadlines_in_one_message_are_read_separately(self):
        jobs = _parse(FIXTURES / "00000004.eml")
        assert {j.closing_date for j in jobs} == {date(2026, 8, 16), date(2026, 8, 30)}


class TestNotAnAlert:
    """Prosple's discriminator cannot be the sender or the subject.

    `richard.mckeon@prosple.com` sends both the listings and the marketing,
    and the subject lines that sound most like alerts are the ones with no
    jobs in them -- "Hey Andrew, Get started with employers!" has none while
    "Hey Andrew, ready to land your dream role?" has ten.
    """

    @pytest.mark.parametrize("path", NOT_ALERTS, ids=lambda p: p.name)
    def test_mail_without_listings_yields_nothing(self, path):
        assert _parse(path) == []

    def test_a_marketing_subject_line_still_yields_its_listings(self):
        """The message this parser would have missed if it gated on subject."""
        jobs = _parse(FIXTURES / "00000003.eml")
        assert len(jobs) == 10

    def test_the_gate_is_structural_not_sender_based(self):
        """Same From address on both sides of the gate."""
        def sender(path):
            return email.message_from_bytes(path.read_bytes()).get("From")

        assert sender(FIXTURES / "00000003.eml") == sender(
            FIXTURES / "not-alerts" / "00000007.eml"
        )


class TestPromotedCards:
    """A sponsored card links its title on its own and puts the details under
    a fourth link whose block opens "( Promoted)" -- which was read as the
    title. Woodside's 2027 Engineering Internship Program was stored, and
    shown, as a job called "( Promoted)". promoted-card-1.eml is that mail."""

    @pytest.fixture
    def cards(self):
        return _parse(FIXTURES / "promoted-card-1.eml")

    def test_the_title_is_the_program_not_the_badge(self, cards):
        first = cards[0]
        assert first.title == "2027 Engineering Internship Program (Victoria)"
        assert first.company == "Woodside Energy"

    def test_the_details_under_the_badge_are_still_read(self, cards):
        first = cards[0]
        assert first.closing_date == date(2026, 8, 31)
        assert first.salary_min == 75000.0

    def test_no_title_is_a_badge_or_the_employer(self, cards):
        for job in cards:
            assert "promoted" not in job.title.lower()
            assert job.title != job.company


class TestApplyByTemplate:
    """The template Prosple has sent since 15 Nov 2026.

    The deadline line reads "Apply by 31 December 2026" where it used to read
    "Applications close ...", the cards state no location, and each card
    repeats its employer inside the block. Missed, the deadline line became
    the location and every Prosple deadline was lost for a month.
    """

    @pytest.fixture
    def daily(self):
        return prosple.parse(
            email.message_from_bytes((FIXTURES / "00000108.eml").read_bytes()),
            date(2026, 12, 19),
        )

    def test_apply_by_is_the_closing_date(self, daily):
        slb = next(j for j in daily if j.company == "SLB Australia")
        assert slb.closing_date == date(2026, 12, 31)
        assert all(j.closing_date is not None for j in daily)

    def test_a_yearless_deadline_is_read_against_the_send_date(self):
        """Read in a December backlog, "30 November" in a 15 Nov email is
        this year's -- not next November's."""
        jobs = prosple.parse(
            email.message_from_bytes((FIXTURES / "00000108.eml").read_bytes()),
            date(2027, 1, 20),
        )
        readygrad = next(j for j in jobs if j.company == "Readygrad")
        assert readygrad.closing_date == date(2026, 11, 30)

    def test_the_deadline_line_is_not_the_location(self, daily):
        for job in daily:
            assert not job.location.lower().startswith("apply by")

    def test_the_employer_line_is_not_the_location(self):
        jobs = prosple.parse(
            email.message_from_bytes((FIXTURES / "00000132.eml").read_bytes()),
            date(2026, 12, 19),
        )
        assert jobs
        for job in jobs:
            assert job.location != job.company

    def test_the_salary_is_still_read(self, daily):
        slb = next(j for j in daily if j.company == "SLB Australia")
        assert (slb.salary_min, slb.salary_max) == (35.0, 37.0)
        assert slb.salary_period == "hour"
