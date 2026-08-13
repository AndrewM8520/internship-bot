"""SEEK Grad / GradConnection parser, against real captured mail.

Layered on purpose:

* INVARIANTS run over every alert fixture in the directory, so a newly
  captured .eml is covered the moment it is dropped in -- no test changes.
* SHAPE asserts the specific values in one known message.
* NOT-ALERTS covers the mail that shares the label but is not a job alert.
  The `src/gradconnection` label catches account mail too, and a parser that
  raised on a welcome email would take the whole ingest down with it.
"""

import email
from datetime import date
from pathlib import Path

import pytest

from src.parsers import gradconnection

FIXTURES = Path(__file__).parent / "fixtures" / "email" / "gradconnection"
TODAY = date(2026, 8, 12)


def _load(path: Path):
    return email.message_from_bytes(path.read_bytes())


def _parse(path: Path):
    return gradconnection.parse(_load(path), TODAY)


ALERTS = sorted(FIXTURES.glob("*.eml"))
NOT_ALERTS = sorted((FIXTURES / "not-alerts").glob("*.eml"))


@pytest.fixture
def jobs():
    return _parse(FIXTURES / "alert-closing-soon.eml")


class TestInvariants:
    """Must hold for every alert fixture, current and future."""

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_produces_listings(self, path):
        assert _parse(path), f"{path.name} parsed to nothing"

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_every_listing_is_well_formed(self, path):
        for job in _parse(path):
            assert job.title.strip()
            assert job.company.strip()
            assert job.source == "gradconnection"
            assert job.source_ids.split(":", 1)[1]
            assert job.first_seen == job.last_seen == TODAY

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_listing_claims_a_complete_description(self, path):
        """Alerts carry a teaser. Claiming otherwise would let eligibility.py
        infer `open` from text the SENDER truncated."""
        assert all(j.description_is_complete is False for j in _parse(path))

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_salary_is_ever_marked_estimated(self, path):
        """A figure printed in an alert is the employer's, not a model's."""
        assert all(j.salary_is_estimated is False for j in _parse(path))

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_identities_are_unique_within_a_message(self, path):
        ids = [j.source_ids for j in _parse(path)]
        assert len(ids) == len(set(ids))

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_subscriber_identifier_reaches_a_stored_field(self, path):
        """actor_id is the reader's uuid and rides on every link in the
        message. It must not end up in jobs.db, and from there in the Sheet."""
        for job in _parse(path):
            assert "actor_id" not in job.url
            assert "email_id" not in job.url

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_parsing_is_deterministic(self, path):
        assert [j.source_ids for j in _parse(path)] == \
            [j.source_ids for j in _parse(path)]


class TestShape:
    """Specific values from tests/fixtures/.../alert-closing-soon.eml."""

    def test_finds_every_listing_and_no_chrome(self, jobs):
        assert [j.title for j in jobs] == [
            "Mechanical Engineering Internships",
            "Summer Internship - Acoustics Engineering",
            "Summer Internship - Fire Protection / Safety Engineering",
            "Work Ready Virtual Experience Program",
        ]

    def test_title_comes_from_the_anchor_attribute(self, jobs):
        """The visible title is an <h2> INSIDE the link, so the anchor's own
        text is empty; `title="Apply to X"` is the reliable copy."""
        assert jobs[1].title == "Summer Internship - Acoustics Engineering"

    def test_company_comes_from_the_logo_alt_text(self, jobs):
        assert [j.company for j in jobs] == \
            ["Gradability", "AECOM", "AECOM", "SEEK Grad"]
        assert jobs[1].company_norm == "aecom"

    def test_location_is_extracted_and_bucketed(self, jobs):
        assert jobs[1].location == "Sydney"
        assert jobs[1].location_bucket == "sydney_metro"
        assert jobs[2].location_bucket == "other_state"      # Brisbane

    def test_extra_locations_are_not_inflated_into_national(self, jobs):
        """'Canberra and 5 other locations' does not say where the other five
        are. Calling that `national` would flatter the location score for a
        job that may be nowhere near Sydney."""
        assert jobs[0].location == "Canberra"
        assert jobs[0].location_bucket == "other_state"

    def test_closing_date_is_parsed_from_the_closing_line(self, jobs):
        # "Closing: 01:59 PM, 13th Aug 2026" -- the time must not confuse it.
        assert all(j.closing_date == date(2026, 8, 13) for j in jobs)

    def test_stated_salary_is_captured(self, jobs):
        assert (jobs[1].salary_min, jobs[1].salary_max) == (60000.0, 70000.0)
        assert jobs[1].salary_is_estimated is False

    def test_absent_salary_stays_none(self, jobs):
        assert jobs[0].salary_min is None

    def test_posted_date_comes_from_the_message_header(self, jobs):
        assert all(j.posted_date == date(2026, 8, 11) for j in jobs)

    def test_identity_falls_back_to_a_content_hash(self, jobs):
        """There is no job slug to key on: every link is an opaque
        /track-link/<uuid>. The content hash is stable across sends, which
        that uuid may not be."""
        from src.parsers.links import content_id
        assert jobs[1].source_ids == "gradconnection:" + content_id(
            "gradconnection", jobs[1].company_norm, jobs[1].title_norm
        )

    def test_two_roles_at_one_employer_stay_distinct(self, jobs):
        """Both AECOM, both 'Summer Internship - ...'. A weaker identity
        would collapse them into one row."""
        assert jobs[1].source_ids != jobs[2].source_ids

    def test_snippet_is_captured_for_the_classifier(self, jobs):
        assert "AECOM" in jobs[1].description


class TestNotAlerts:
    @pytest.mark.parametrize("path", NOT_ALERTS, ids=lambda p: p.name)
    def test_account_mail_yields_nothing_and_does_not_raise(self, path):
        """The label catches welcome and verification mail too. Raising here
        would take the whole ingest down."""
        assert _parse(path) == []


class TestRobustness:
    def test_a_message_with_no_html_part_returns_nothing(self):
        msg = email.message_from_string(
            "From: a@b.com\nSubject: x\nContent-Type: text/plain\n\nno html here"
        )
        assert gradconnection.parse(msg, TODAY) == []

    def test_html_without_the_campaign_marker_yields_nothing(self):
        msg = email.message_from_string(
            "From: a@b.com\nSubject: x\nContent-Type: text/html\n\n"
            "<html><body><a href='https://example.com/about'>About us</a></body></html>"
        )
        assert gradconnection.parse(msg, TODAY) == []

    def test_a_campaign_row_missing_its_logo_still_parses(self):
        msg = email.message_from_string(
            "From: a@b.com\nSubject: x\nContent-Type: text/html\n\n"
            "<table><tr class='each-campaign'><td>"
            "<a href='https://au.gradconnection.com/track-link/abc/' "
            "title='Apply to Robotics Intern'><h2>Robotics Intern</h2></a>"
            "<p>Cochlear</p><p>Sydney</p><p>Closing:</p><p>01:00 PM, 30th Sep 2026</p>"
            "</td></tr></table>"
        )
        jobs = gradconnection.parse(msg, TODAY)
        assert len(jobs) == 1
        assert jobs[0].title == "Robotics Intern"
        assert jobs[0].company == "Cochlear"
        assert jobs[0].closing_date == date(2026, 9, 30)

    def test_a_listing_with_no_closing_date_is_kept_with_none(self):
        msg = email.message_from_string(
            "From: a@b.com\nSubject: x\nContent-Type: text/html\n\n"
            "<table><tr class='each-campaign'><td>"
            "<a href='https://au.gradconnection.com/track-link/abc/' "
            "title='Apply to Workshop Assistant'><h2>Workshop Assistant</h2></a>"
            "<p>Marand</p><p>Melbourne</p></td></tr></table>"
        )
        jobs = gradconnection.parse(msg, TODAY)
        assert len(jobs) == 1
        assert jobs[0].closing_date is None
