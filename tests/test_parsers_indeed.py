"""Indeed parser, against real captured mail.

Two templates share the label and they fail differently, so both are covered:
the daily alert carries a real job id, the activation mail carries none at all.
"""

import email
from datetime import date
from pathlib import Path

import pytest

from src.parsers import indeed

FIXTURES = Path(__file__).parent / "fixtures" / "email" / "indeed"
TODAY = date(2026, 8, 14)

ALERTS = sorted(FIXTURES.glob("*.eml"))
#: Subject: "<title> at <company>" -- the jk-bearing daily template.
DAILY = FIXTURES / "00000004.eml"
#: Subject: "Your job alert for … is now active" -- links are opaque wrappers.
ACTIVATION = FIXTURES / "00000001.eml"


def _parse(path: Path):
    return indeed.parse(email.message_from_bytes(path.read_bytes()), TODAY)


class TestInvariants:
    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_produces_listings(self, path):
        assert _parse(path)

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_every_listing_is_well_formed(self, path):
        for job in _parse(path):
            assert job.title.strip()
            assert job.company.strip()
            assert job.source == "indeed"
            assert job.description_is_complete is False

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_closing_date_is_ever_invented(self, path):
        """Indeed states none. The block contains "Posted on 11/8/2026",
        which base.parse_closing_date would happily read as a deadline if it
        were ever run over the block."""
        for job in _parse(path):
            assert job.closing_date is None

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_personalised_token_is_stored(self, path):
        """"This email contains secure links that are personalised to you" --
        Indeed's own words. qd/rd/tk survive links.clean(), so the URL is
        rebuilt from the job id instead."""
        for job in _parse(path):
            for token in ("qd=", "rd=", "tk=", "alid=", "clk", "engage."):
                assert token not in job.url

    @pytest.mark.parametrize("path", ALERTS, ids=lambda p: p.name)
    def test_no_chrome_is_mistaken_for_a_field(self, path):
        for job in _parse(path):
            blob = f"{job.title} {job.company} {job.location}".lower()
            for chrome in ("view all jobs", "manage this job alert",
                           "easily apply", "salaries estimated", "days ago"):
                assert chrome not in blob


class TestDailyAlert:
    @pytest.fixture
    def job(self):
        (only,) = _parse(DAILY)
        return only

    def test_identity_is_the_real_indeed_job_id(self, job):
        assert job.source_ids == "indeed:25b2bd2685963208"

    def test_url_is_rebuilt_from_the_id(self, job):
        assert job.url == "https://au.indeed.com/viewjob?jk=25b2bd2685963208"

    def test_fields_split_off_separate_lines(self, job):
        assert job.title == "2026/27 Student Engineer - Transit"
        assert job.company == "Hatch"
        assert job.location == "Sydney NSW"
        assert job.location_bucket == "sydney_metro"


class TestActivationMail:
    """The "your job alert is now active" mail carries a listing too, but
    every link in it is an opaque engage.indeed.com wrapper."""

    @pytest.fixture
    def job(self):
        (only,) = _parse(ACTIVATION)
        return only

    def test_the_listing_is_still_extracted(self, job):
        assert job.title == "2026/27 Student Engineer - Transit"
        assert job.company == "Hatch"

    def test_identity_falls_back_to_a_content_hash(self, job):
        """No id is recoverable, so the content hash is the honest answer --
        stable across sends, unlike the wrapper token."""
        assert job.source_ids.startswith("indeed:h")

    def test_the_star_rating_is_not_part_of_the_company_name(self, job):
        """This template renders "Hatch   3.9     - Sydney NSW" on one line."""
        assert job.company == "Hatch"
        assert job.location == "Sydney NSW"

    def test_url_is_empty_rather_than_a_tracking_wrapper(self, job):
        """dedupe.py fills an empty url from the row it merges in; storing the
        wrapper would put a per-send token in the sheet forever."""
        assert job.url == ""

    def test_it_carries_a_description_the_daily_alert_does_not(self, job):
        assert "Hatch Student Vacation Program" in job.description


class TestSponsoredCard:
    """A sponsored card links through `/pagead/clk` and carries no `jk`.

    Every card of the casual "title:(assembler OR ...)" alert was one from
    16 to 29 Nov 2026, and all ten messages parsed to zero listings.
    """

    SPONSORED = FIXTURES / "00000093.eml"
    #: Two ordinary jk cards, one sponsored-free: the mix must not change.
    MIXED = FIXTURES / "00000133.eml"

    @pytest.fixture
    def job(self):
        (only,) = _parse(self.SPONSORED)
        return only

    def test_the_listing_is_extracted(self, job):
        assert job.title == "Production Operator"
        assert job.company == "in2 Staffing Solutions"
        assert job.location == "Bella Vista NSW"

    def test_identity_falls_back_to_a_content_hash(self, job):
        """No job id exists; the ad's campaign key only groups its anchors."""
        assert job.source_ids.startswith("indeed:h")

    def test_the_link_is_a_search_not_the_ad_tracker(self, job):
        assert job.url.startswith("https://au.indeed.com/jobs?q=")
        assert " " not in job.url
        assert "Production%20Operator" in job.url

    def test_ordinary_cards_keep_their_job_ids(self):
        ids = {j.source_ids for j in _parse(self.MIXED)}
        assert ids == {"indeed:95eabfc3e4ea5e88", "indeed:d58fcc4995f04a89"}


class TestCrossMessage:
    def test_the_same_job_in_both_templates_shares_company_and_title(self):
        """These arrive with DIFFERENT source_ids -- a real jk from the daily
        alert, a content hash from the activation mail -- so dedup stage 1
        cannot match them and stage 2 has to. See tests/test_dedupe.py."""
        (daily,) = _parse(DAILY)
        (activation,) = _parse(ACTIVATION)
        assert daily.source_ids != activation.source_ids
        assert daily.company_norm == activation.company_norm
        assert daily.title_norm == activation.title_norm


class TestNotAnAlert:
    def test_mail_from_another_indeed_sender_is_ignored(self):
        raw = DAILY.read_bytes()
        other = email.message_from_bytes(
            raw.replace(b"donotreply@jobalert.indeed.com", b"messages@indeed.com")
               .replace(b"Subject: 2026/27 Student Engineer - Transit at Hatch",
                        b"Subject: Your resume was viewed")
        )
        assert indeed.parse(other, TODAY) == []


class TestTheSubjectFallback:
    """The sender gate is the real discriminator; the subject is what carries
    the load if the address ever changes. A bare `\\bat\\b` accepted almost
    every subject Indeed sends, so those messages would pass the gate, parse
    to zero listings and land in the `empty` column -- the parser-rot signal
    the project relies on, poisoned by the mail that was never an alert."""

    def _from_a_stranger(self, subject: str):
        raw = DAILY.read_bytes()
        message = email.message_from_bytes(
            raw.replace(b"donotreply@jobalert.indeed.com", b"messages@indeed.com")
               .replace(b"Subject: 2026/27 Student Engineer - Transit at Hatch",
                        f"Subject: {subject}".encode())
        )
        return indeed.parse(message, TODAY)

    @pytest.mark.parametrize("subject", [
        "Your resume was viewed at Hatch",
        "Look at these employers hiring now",
        "Thanks for signing up at Indeed",
        "Take a look at your account settings",
    ])
    def test_ordinary_mail_no_longer_slips_through_on_the_word_at(self, subject):
        assert self._from_a_stranger(subject) == []

    @pytest.mark.parametrize("subject", [
        "New jobs for you",
        "Your job alert: mechanical intern",
        "3 new vacancies in Sydney NSW",
    ])
    def test_alert_shaped_subjects_still_pass(self, subject):
        assert self._from_a_stranger(subject), subject

    def test_the_real_daily_alert_is_gated_on_its_sender(self):
        """Its subject IS the listing -- "<title> at <company>" -- so there is
        no alert vocabulary in it to match. The sender is what passes it."""
        assert _parse(DAILY)
