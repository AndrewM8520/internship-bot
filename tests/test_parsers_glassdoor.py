"""Glassdoor alerts. Fixtures are real (2026-10), redacted: the "Engineering
Intern" and "Engineering Internship" alerts, and a "Your job search" mail."""

import email
from datetime import date
from pathlib import Path

import pytest

from src.parsers import glassdoor, parse_message
from src.parsers.redact import find_leaks

FIXTURES = Path(__file__).parent / "fixtures" / "email" / "glassdoor"
ALL = sorted(FIXTURES.glob("*.eml"))
TODAY = date(2026, 10, 18)


def _parse(name: str):
    return glassdoor.parse(email.message_from_bytes((FIXTURES / name).read_bytes()), TODAY)


@pytest.fixture(scope="module")
def alert():
    return _parse("00000119.eml")


class TestInvariants:
    @pytest.mark.parametrize("path", ALL, ids=lambda p: p.name)
    def test_every_card_has_title_company_and_a_clean_url(self, path):
        jobs = glassdoor.parse(email.message_from_bytes(path.read_bytes()), TODAY)
        assert jobs
        for job in jobs:
            assert job.title and job.company
            assert job.url.startswith("https://www.glassdoor.com.au/job-listing/j?jl=")
            assert "uido" not in job.url and "guid" not in job.url
            assert job.source_ids.startswith("glassdoor:")
            assert job.description_is_complete is False

    def test_registered(self):
        msg = email.message_from_bytes((FIXTURES / "00000119.eml").read_bytes())
        assert len(parse_message("glassdoor", msg, TODAY)) == 11


class TestFields:
    def test_card_fields(self, alert):
        job = next(j for j in alert if j.title == "Intern, Critical Facilities")
        assert job.company == "Equinix"                  # rating stripped
        assert job.location == "Sydney"
        assert job.posted_date == date(2026, 10, 14)     # "3d" before the send

    def test_employer_salary_is_kept_with_its_period(self, alert):
        job = next(j for j in alert if j.title == "IT Support Engineer")
        assert (job.salary_min, job.salary_max, job.salary_period) == (55000.0, 85000.0, "year")
        hourly = next(j for j in alert if j.title == "Desktop Technician")
        assert (hourly.salary_min, hourly.salary_period) == (34.0, "hour")

    def test_glassdoors_own_estimate_is_never_stored(self, alert):
        job = next(j for j in alert if j.title == "Acoustician")    # "Glassdoor Est."
        assert job.salary_min is None and job.salary_max is None

    def test_the_alert_name_is_not_put_in_the_description(self, alert):
        # "Job alert: Engineering Internship" in the description made the
        # role gate call every card a student role.
        assert all("intern" not in j.description.lower() for j in alert
                   if "intern" not in j.title.lower())

    def test_a_card_with_no_location(self):
        jobs = _parse("00000099.eml")
        job = next(j for j in jobs if j.title.startswith("Subject Matter Expert"))
        assert job.company == "HCLTech" and job.location == ""


class TestOtherShapes:
    def test_your_job_search_mail_parses_its_jobs_not_its_forum_posts(self):
        jobs = _parse("00000106.eml")
        titles = [j.title for j in jobs]
        assert "Graduate Electrical Engineers" in titles
        assert len(jobs) == 7
        assert not any("interview" in t.lower() for t in titles)

    def test_another_sender_is_not_glassdoor(self):
        raw = (FIXTURES / "00000119.eml").read_bytes().replace(
            b"noreply@glassdoor.com", b"someone@example.com")
        assert glassdoor.parse(email.message_from_bytes(raw), TODAY) == []


class TestRedaction:
    @pytest.mark.parametrize("path", ALL, ids=lambda p: p.name)
    def test_listing_ids_survived_redaction(self, path):
        # `&amp;jobListingId=` was blanked until redact stripped the "amp;".
        assert b"jobListingId=10" in path.read_bytes() or b"jobListingId=3D10" in path.read_bytes()


class TestPostedAge:
    def test_a_floor_is_not_a_date(self):
        sent = date(2026, 10, 17)
        assert glassdoor._posted("3d", sent) == date(2026, 10, 14)
        assert glassdoor._posted("15h", sent) == sent
        assert glassdoor._posted("Just posted", sent) == sent
        assert glassdoor._posted("30d+", sent) is None
        assert glassdoor._posted("1m", sent) is None

    def test_a_card_older_than_thirty_days_is_not_dated_to_the_send(self):
        """The real alert, with one card's age changed from "3d" to "30d+".
        `_posted` returned None for it and the caller then substituted the
        send date -- the one answer the age rules out."""
        raw = (FIXTURES / "00000119.eml").read_bytes()
        msg = email.message_from_bytes(raw)
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                html = part.get_payload(decode=True).decode("utf-8")
                assert html.count(">3d<") == 1
                del part["Content-Transfer-Encoding"]
                part.set_payload(html.replace(">3d<", ">30d+<"), charset="utf-8")
        jobs = glassdoor.parse(msg, TODAY)
        job = next(j for j in jobs if j.title == "Intern, Critical Facilities")
        assert job.posted_date is None
        assert len(jobs) == 11                      # nothing else moved
