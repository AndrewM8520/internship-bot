"""Macquarie "Jobs of the Week" -- forwarded from his uni Outlook.

Both fixtures are real forwarded editions (2026-09-25), so the invariants
here are the real numbers: 91 and 92 listings, every one with an employer
and a closing date.
"""

import email
from datetime import date
from pathlib import Path

import pytest

from src.parsers import macquarie, parse_message
from src.parsers.links import native_id

FIXTURES = Path(__file__).parent / "fixtures" / "email" / "macquarie"
EDITIONS = sorted(FIXTURES.glob("*.eml"))
#: What each real edition holds once volunteering is declined. The newsletter
#: shrank through October: 91 listings in September, 24 by 5 November.
LISTINGS = {"00000566.eml": 91, "00000567.eml": 92, "00000005.eml": 95,
            "00000007.eml": 38, "00000008.eml": 24}
TODAY = date(2026, 9, 25)


def _parse(path: Path):
    return macquarie.parse(email.message_from_bytes(path.read_bytes()), TODAY)


@pytest.fixture(scope="module")
def jobs():
    return _parse(FIXTURES / "00000566.eml")


class TestInvariants:
    @pytest.mark.parametrize("path", EDITIONS, ids=lambda p: p.name)
    def test_every_job_link_becomes_a_listing(self, path):
        assert len(_parse(path)) == LISTINGS[path.name]

    @pytest.mark.parametrize("path", EDITIONS, ids=lambda p: p.name)
    def test_every_listing_has_employer_url_and_deadline(self, path):
        for job in _parse(path):
            assert job.title and job.company, job
            assert job.url.startswith("https://www.careerhub.mq.edu.au/students/jobs/"), job.url
            assert job.closing_date is not None, job.title
            assert job.source == "macquarie"
            assert job.description_is_complete is False

    @pytest.mark.parametrize("path", EDITIONS, ids=lambda p: p.name)
    def test_identity_is_the_careerhub_id(self, path):
        for job in _parse(path):
            assert native_id(job.url).isdigit(), job.url
            assert job.source_ids == f"macquarie:{native_id(job.url)}"

    @pytest.mark.parametrize("path", EDITIONS, ids=lambda p: p.name)
    def test_no_tracking_wrapper_is_stored(self, path):
        for job in _parse(path):
            assert "et.careerhub.com.au" not in job.url

    @pytest.mark.parametrize("path", EDITIONS, ids=lambda p: p.name)
    def test_no_duplicate_ids(self, path):
        ids = [job.source_ids for job in _parse(path)]
        assert len(ids) == len(set(ids))

    def test_registered(self):
        msg = email.message_from_bytes((FIXTURES / "00000566.eml").read_bytes())
        assert len(parse_message("macquarie", msg, TODAY)) == 91


class TestFields:
    def _by_title(self, jobs, prefix):
        return next(j for j in jobs if j.title.startswith(prefix))

    def test_title_survives_outlooks_rewrap(self, jobs):
        # The anchor text is "Paralegal\n/ Legal Secretary ..." on the wire.
        job = self._by_title(jobs, "Paralegal / Legal Secretary")
        assert job.company == "Newhouse & Arnold Solicitors"
        assert job.location == ""                    # genuinely absent
        assert job.closing_date == date(2026, 9, 27)

    def test_four_cell_row(self, jobs):
        job = self._by_title(jobs, "Production Operators")
        assert job.company == "HUBER+SUHNER"
        assert job.location == "Frenchs Forest"
        assert job.closing_date == date(2026, 9, 30)

    def test_section_is_carried_as_the_description(self, jobs):
        assert self._by_title(jobs, "Production Operators").description == (
            "Casual and part-time listing from MQ Student Employment"
        )
        assert self._by_title(jobs, "Mechanical Engineer - Cotton").description == (
            "Internships listing from MQ Student Employment"
        )
        assert self._by_title(jobs, "Junior Project Engineer").description == (
            "Full-time listing from MQ Student Employment"
        )
        assert self._by_title(jobs, "Civil Engineer").description.startswith(
            "Jobs open to international students"
        )

    def test_section_counts(self, jobs):
        from collections import Counter
        counts = Counter(j.description.split(" listing")[0] for j in jobs)
        assert counts == {
            "Casual and part-time": 17, "Full-time": 18,
            "Jobs open to international students": 27,
            "Graduate programs": 10, "Internships": 19,
        }

    def test_closing_year_is_inferred(self, jobs):
        assert self._by_title(jobs, "Union Summer 2027").closing_date == date(2026, 11, 1)

    def test_a_2026_27_program_title_is_not_read_as_a_date(self, jobs):
        job = self._by_title(jobs, "Garvan Summer Scholarship Program 2026/27")
        assert job.closing_date == date(2026, 10, 23)


@pytest.fixture(scope="module")
def jobs2():
    return _parse(FIXTURES / "00000567.eml")


class TestSecondEdition:
    def test_apply_now_buttons_are_not_listings(self, jobs2):
        assert not any(j.title.lower().startswith("apply") for j in jobs2)
        assert len(jobs2) == 92

    def test_pasted_apply_now_link_does_not_split_the_row(self, jobs2):
        job = next(j for j in jobs2 if j.title.startswith("Casual Maths Tutor"))
        assert job.title == "Casual Maths Tutor - No experience needed (Casual)"
        assert job.company == "Ezy Math Tutoring"
        assert job.location == "Various"
        assert job.closing_date == date(2026, 10, 5)

    def test_doubled_title_is_undoubled(self, jobs2):
        assert any(j.title == "Casual Holiday Care Educators" for j in jobs2)

    def test_title_continues_outside_the_anchor(self, jobs2):
        assert any(j.title == "Wait Staff (Casual)" for j in jobs2)


class TestNotAnEdition:
    def test_plain_forward_with_no_job_links_is_empty(self):
        raw = (
            b"From: Student <student@example.edu.au>\r\nTo: alerts@example.com\r\n"
            b"Subject: Fw: something else\r\nContent-Type: text/html\r\n\r\n"
            b"<p>Hi, see <a href='https://www.careerhub.mq.edu.au/students/events/detail/1'>event</a></p>"
        )
        assert macquarie.parse(email.message_from_bytes(raw), TODAY) == []


@pytest.fixture(scope="module")
def jobs3():
    return _parse(FIXTURES / "00000005.eml")


class TestFifteenthOctober:
    """The 15 Oct edition: 100 job links, a new volunteering section, and an
    editor's "Closed" for "Closes"."""

    def test_volunteering_is_declined_at_the_door(self, jobs3):
        assert len(jobs3) == 95                      # 100 links, 5 volunteering
        assert not any("volunteer" in j.description.lower() for j in jobs3)
        assert not any("Tanzania" in j.company for j in jobs3)

    def test_closed_is_read_as_the_deadline_not_the_location(self, jobs3):
        job = next(j for j in jobs3 if j.title == "Casual Science Teachers (Biology)")
        assert job.location == ""
        assert job.closing_date == date(2026, 11, 14)

    def test_the_international_section_is_entry_level_work(self, jobs3):
        from src.rolelevel import RoleLevelClassifier
        job = next(j for j in jobs3 if j.title == "Electronics Tester and Assembler")
        assert job.company == "FlameStop" and job.location == "Lane Cove"
        assert RoleLevelClassifier().classify(job.title, job.description).level == "entry"


class TestNovemberLayout:
    """22 Oct - 5 Nov 2026: new headings, a merged "Early career" section, a
    plain "Volunteer" one, and an asterisk in place of the international
    students section. 00000007 is 29 Oct, 00000008 is 5 Nov."""

    @pytest.fixture
    def october(self):
        return _parse(FIXTURES / "00000007.eml")

    @pytest.fixture
    def november(self):
        return _parse(FIXTURES / "00000008.eml")

    def test_the_volunteer_section_is_declined_at_the_door(self, november):
        titles = [j.title for j in november]
        assert not any("Lifeline" in t or "Younger Adults" in t for t in titles)
        assert "Volunteer" not in {j.description.split(" listing")[0] for j in november}

    def test_close_is_read_as_the_deadline(self, october):
        """"Close 26 Nov*" for "Closes": the listing was stored with no
        deadline, on the one source that states one every time."""
        rater = next(j for j in october if j.title.startswith("Quality Assurance Rater"))
        assert rater.closing_date == date(2026, 11, 26)
        assert rater.location == "Australia"
        assert all(j.closing_date for j in october)

    def test_the_international_asterisk_is_not_part_of_the_date(self, november):
        physio = next(j for j in november if j.title.startswith("Physiotherapist"))
        assert physio.closing_date == date(2026, 11, 25)
        assert physio.location == "Menai"

    def test_the_asterisk_does_not_claim_the_trusted_section_phrase(self, november):
        """It also sits on Full-time listings, so it is not the board saying
        "part-time student work" the way the old section was."""
        assert not any("international students" in j.description.lower()
                       for j in november)

    def test_early_career_is_a_section_of_its_own(self, november):
        grad = next(j for j in november if j.title == "Graduate Geotechnical Engineer")
        assert grad.description == "Early career listing from MQ Student Employment"

    def test_sections(self, november):
        from collections import Counter
        assert Counter(j.description.split(" listing")[0] for j in november) == {
            "Casual and part-time": 10, "Full-time": 9, "Early career": 5}

    def test_an_unknown_heading_is_never_written_into_the_description(self):
        """The description is classifier input. A spotlight heading such as
        "Internship in Jakarta" above a job link made that link a student
        role by its section name alone."""
        html = ('<h3>Internship in Jakarta</h3><ul><li>'
                '<a href="https://www.careerhub.mq.edu.au/students/jobs/1">Site Manager</a>'
                ' | Acme | Sydney | Closes 23 Oct</li></ul>')
        assert macquarie._headings(html) == [(0, "")]

    def test_a_date_must_follow_close(self):
        assert macquarie._fields("Analyst | Close the Loop | Sydney | Closes 3 Dec") == (
            "Analyst", "Close the Loop", "Sydney", "3 Dec")


def test_a_yearless_deadline_is_read_against_the_send_date():
    """An edition read late -- a backlog after an outage -- must not roll
    "Closes 11 Nov" forward to next November."""
    path = FIXTURES / "00000008.eml"
    on_time = macquarie.parse(email.message_from_bytes(path.read_bytes()),
                              date(2026, 11, 5))
    late = macquarie.parse(email.message_from_bytes(path.read_bytes()),
                           date(2027, 1, 20))
    assert [j.closing_date for j in late] == [j.closing_date for j in on_time]
    assert all(j.closing_date.year == 2026 for j in late if j.closing_date
               and j.closing_date.month >= 11)
