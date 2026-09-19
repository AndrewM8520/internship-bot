"""LinkedIn parser, against real captured alerts.

The only source that carries real job ids, so this is where dedup stage 1
actually gets exercised end to end.
"""

import email
from datetime import date
from pathlib import Path

import pytest

from src.parsers import linkedin

FIXTURES = Path(__file__).parent / "fixtures" / "email" / "linkedin"
TODAY = date(2026, 8, 12)

ALERTS = sorted(FIXTURES.glob("*.eml"))


def _parse(path: Path):
    return linkedin.parse(email.message_from_bytes(path.read_bytes()), TODAY)


@pytest.fixture
def jobs():
    return _parse(FIXTURES / "alert-5.eml")


class TestInvariants:
    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_produces_listings(self, path):
        assert _parse(path)

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_every_listing_is_well_formed(self, path):
        for job in _parse(path):
            assert job.title.strip()
            assert job.company.strip()
            assert job.source == "linkedin"
            assert job.description_is_complete is False

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_identity_is_the_real_job_id(self, path):
        """Unlike Seek and SEEK Grad, LinkedIn puts a genuine numeric job id
        in the URL, so these match on dedup stage 1 rather than by content."""
        for job in _parse(path):
            native = job.source_ids.split(":", 1)[1]
            assert native.isdigit(), f"{native} is not a LinkedIn job id"

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_account_scoped_token_is_stored(self, path):
        """The emailed href carries savedSearchAuthToken, and
        alertAction=markasviewed MUTATES the alert when followed. Neither may
        reach jobs.db, and from there the Google Sheet."""
        for job in _parse(path):
            native = job.source_ids.split(":", 1)[1]
            assert job.url == f"https://www.linkedin.com/jobs/view/{native}"
            for token in ("savedSearchAuthToken", "alertAction", "otpToken",
                          "midToken", "trk="):
                assert token not in job.url

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_identities_are_unique_within_a_message(self, path):
        ids = [j.source_ids for j in _parse(path)]
        assert len(ids) == len(set(ids))


class TestShape:
    def test_title_company_and_location_split(self, jobs):
        """LinkedIn renders 'Company · Location' on one line."""
        apple = jobs[0]
        assert apple.title.startswith("2027 Apple Internship")
        assert apple.company == "Apple"
        assert apple.location == "Sydney, New South Wales, Australia"
        assert apple.location_bucket == "sydney_metro"

    def test_a_company_with_a_bracketed_name_survives(self, jobs):
        aemo = next(j for j in jobs if "Internship Pool" in j.title)
        assert aemo.company == "Australian Energy Market Operator (AEMO)"

    def test_interstate_is_bucketed_not_dropped(self):
        jobs = _parse(FIXTURES / "alert-6.eml")
        melbourne = next(j for j in jobs if "Melbourne" in j.location)
        assert melbourne.location_bucket == "other_state"

    def test_social_proof_is_not_mistaken_for_a_field(self, jobs):
        """'158 school alumni' and 'Actively recruiting' sit between the
        fields and would otherwise be read as the company."""
        for job in jobs:
            assert "alumni" not in job.company.lower()
            assert "actively recruiting" not in job.company.lower()

    def test_no_closing_date_is_invented(self, jobs):
        """LinkedIn alerts carry no deadline. None keeps closing_urgency out
        of the weighted sum instead of scoring it as zero."""
        assert all(j.closing_date is None for j in jobs)

    def test_no_salary_is_invented(self, jobs):
        assert all(j.salary_min is None for j in jobs)


class TestCrossMessage:
    def test_the_same_job_in_two_alerts_shares_one_id(self):
        """Two alerts for overlapping saved searches. The job id is the same
        number in both, so these collapse to one row."""
        a = {j.source_ids for j in _parse(FIXTURES / "alert-4.eml")}
        b = {j.source_ids for j in _parse(FIXTURES / "alert-5.eml")}
        assert a & b, "expected overlapping listings across the two alerts"


class TestNotAnAlert:
    def test_mail_from_another_linkedin_sender_is_ignored(self):
        raw = (FIXTURES / "alert-5.eml").read_bytes()
        other = email.message_from_bytes(
            raw.replace(b"jobalerts-noreply@linkedin.com", b"messages@linkedin.com")
                .replace(b"Subject: Internship: your job alert",
                         b"Subject: You have a new connection")
        )
        assert linkedin.parse(other, TODAY) == []


class TestTheWholeCardInOneLink:
    """"X is hiring" recommendation mail wraps the whole card in one link, so
    the anchor text is "Title\\n\\nCompany · Location\\n\\nEasy Apply". Taken
    whole, that was the title: 27 stored rows on 2026-09-19, none of which
    could merge with the same job from another source, and one filed under
    the employer "Graduate Engineer". hiring-card-1.eml is that real mail."""

    @pytest.fixture
    def cards(self):
        return _parse(FIXTURES / "hiring-card-1.eml")

    def test_the_title_is_the_first_line_only(self, cards):
        assert [j.title for j in cards] == [
            "2026 Robotics Engineer Intern",
            "Graduate Applications Engineer",
            "Graduate Engineer (Airports)",
        ]

    def test_company_and_location_come_from_the_card(self, cards):
        assert (cards[0].company, cards[0].location) == \
            ("Anduril Industries", "Sydney, NSW")

    def test_no_title_anywhere_carries_a_line_break_or_a_separator(self):
        for path in ALERTS:
            for job in _parse(path):
                assert "\n" not in job.title and "·" not in job.title, path.name


class TestTheFooterIsNotAListing:
    """alert-footer-1.eml: the `new` badge pattern was anchored only at the
    start, so it also dropped the company line "New Economy Minerals Jobs ·
    Greater Perth Area". The scan ran on into the footer and stored a job at
    the employer "Manage job alerts", located in "Unsubscribe · Help"."""

    def test_a_company_whose_name_starts_with_new_is_kept(self):
        last = _parse(FIXTURES / "alert-footer-1.eml")[-1]
        assert last.title == "Chemical/Process Engineering Intern"
        assert (last.company, last.location) == \
            ("New Economy Minerals Jobs", "Greater Perth Area")

    def test_no_listing_is_made_of_email_furniture(self):
        for path in ALERTS:
            for job in _parse(path):
                text = f"{job.company} {job.location}".lower()
                assert "manage job alerts" not in text, path.name
                assert "unsubscribe" not in text, path.name

    def test_the_badge_pattern_needs_the_whole_line(self):
        assert linkedin._BADGE.match("New")
        assert linkedin._BADGE.match("Easy Apply")
        assert linkedin._BADGE.match("3 school alumni work here")
        assert not linkedin._BADGE.match("New Economy Minerals Jobs · Greater Perth Area")
        assert not linkedin._BADGE.match("Newcrest Mining · Orange, NSW")
