from datetime import date

import pytest

from src.parsers.base import (
    ParsedListing,
    parse_closing_date,
    parse_salary,
    salary_period,
    to_job,
)

TODAY = date(2026, 8, 12)


class TestClosingDate:
    def test_absent_is_none_not_a_guess(self):
        # score.py drops the factor entirely on None. Guessing would be worse.
        assert parse_closing_date("Great role at a great company", TODAY) is None
        assert parse_closing_date("", TODAY) is None

    def test_relative_days(self):
        assert parse_closing_date("Closes in 3 days", TODAY) == date(2026, 8, 15)
        assert parse_closing_date("Closing in 14 days", TODAY) == date(2026, 8, 26)

    def test_relative_weeks(self):
        assert parse_closing_date("Closes in 2 weeks", TODAY) == date(2026, 8, 26)

    def test_today_and_tomorrow(self):
        assert parse_closing_date("Closes today!", TODAY) == TODAY
        assert parse_closing_date("Closing tomorrow", TODAY) == date(2026, 8, 13)

    def test_days_left_phrasing(self):
        assert parse_closing_date("Only 5 days left to apply", TODAY) == date(2026, 8, 17)

    def test_day_month_year(self):
        assert parse_closing_date("Applications close 14 September 2026", TODAY) \
            == date(2026, 9, 14)
        assert parse_closing_date("Closes 3rd Oct 2026", TODAY) == date(2026, 10, 3)

    def test_month_day_year(self):
        assert parse_closing_date("Closing date: September 14, 2026", TODAY) \
            == date(2026, 9, 14)

    def test_numeric_is_day_first(self):
        # Australian data. 09/10/2026 is 9 October, not 10 September.
        assert parse_closing_date("Closes 09/10/2026", TODAY) == date(2026, 10, 9)

    def test_iso(self):
        assert parse_closing_date("closing_date: 2026-09-14", TODAY) == date(2026, 9, 14)

    def test_missing_year_rolls_forward(self):
        """An alert in December saying '14 January' means next January.
        Defaulting to the current year dates it into the past, and score.py
        treats a past date as expired -- burying the urgent listing."""
        december = date(2026, 12, 20)
        assert parse_closing_date("Applications close 14 January", december) \
            == date(2027, 1, 14)

    def test_missing_year_keeps_a_just_passed_date_in_the_current_year(self):
        # Two days ago, not eleven months from now.
        assert parse_closing_date("Closed 10 August", TODAY) == date(2026, 8, 10)

    def test_invalid_date_is_rejected(self):
        assert parse_closing_date("Closes 31/02/2026", TODAY) is None


class TestSalary:
    @pytest.mark.parametrize("text,expected", [
        ("$60,000 - $70,000", (60000.0, 70000.0)),
        ("AUD 66,000 / Year", (66000.0, None)),
        ("$35/hr", (35.0, None)),
        ("AUD 38 / hourly", (38.0, None)),
        ("No pay stated", (None, None)),
    ])
    def test_the_plain_readings(self, text, expected):
        assert parse_salary(text) == expected

    @pytest.mark.parametrize("text,expected", [
        ("$60k", (60000.0, None)),
        ("$60k - $70k", (60000.0, 70000.0)),
        # A `k` on either end of a range applies to both: "$60-70k" means
        # what it looks like.
        ("$60 - 70k", (60000.0, 70000.0)),
    ])
    def test_k_attached_to_an_amount_means_thousands(self, text, expected):
        assert parse_salary(text) == expected

    @pytest.mark.parametrize("text,expected", [
        ("$700 per week", (700.0, None)),
        ("Casual work, $38/hr", (38.0, None)),
        ("$25 per hour, weekend shifts", (25.0, None)),
        ("$40 an hour. Kickstart your career!", (40.0, None)),
    ])
    def test_a_k_elsewhere_in_the_line_does_not_multiply(self, text, expected):
        """The multiplier used to key on the letter appearing ANYWHERE in the
        string, so "$700 per week" stored 700,000 -- three orders of magnitude
        out, into the sheet, and with no period stated it scored as a
        full-marks annual salary. "work", "week" and "weekend" all carry a
        k."""
        assert parse_salary(text) == expected

    def test_a_five_figure_sum_is_never_scaled(self):
        assert parse_salary("$60,000k") == (60000.0, None)

    def test_the_period_is_read_separately_from_the_amount(self):
        assert salary_period("$700 per week") == ""
        assert salary_period("AUD 38 / hourly") == "hour"
        assert salary_period("AUD 66,000 / Year") == "year"


class TestToJob:
    def _listing(self, **kw) -> ParsedListing:
        base = dict(
            title="Engineering Vacation Program",
            company="Arup Australia Pty Ltd",
            location="Sydney NSW",
            url="https://au.gradconnection.com/employers/arup/jobs/arup-vacation-2027/",
            snippet="Join our team.",
        )
        base.update(kw)
        return ParsedListing(**base)

    def test_normalises_and_stamps_identity(self):
        job = to_job(self._listing(), "gradconnection", TODAY)
        assert job.company_norm == "arup"
        assert job.title_norm == "engineering vacation program"
        assert job.location_bucket == "sydney_metro"
        assert job.source == job.all_sources == "gradconnection"
        assert job.source_ids == "gradconnection:arup-vacation-2027"
        assert job.first_seen == job.last_seen == TODAY

    def test_description_is_never_marked_complete(self):
        """Alert emails carry a teaser. If this ever became True,
        eligibility.py would start inferring `open` from text the SENDER
        truncated -- the exact failure its docstring exists to prevent."""
        job = to_job(self._listing(snippet="x" * 5000), "gradconnection", TODAY)
        assert job.description_is_complete is False

    def test_norm_version_is_stamped_so_migration_can_find_it(self):
        from src.normalise import NORM_VERSION
        assert to_job(self._listing(), "gradconnection", TODAY).norm_version == NORM_VERSION

    def test_url_is_cleaned_of_tracking(self):
        job = to_job(
            self._listing(url="https://www.seek.com.au/job/84512345?utm_source=alert"),
            "seek", TODAY,
        )
        assert job.url == "https://www.seek.com.au/job/84512345"

    def test_explicit_native_id_wins_over_url_extraction(self):
        job = to_job(self._listing(native_id="12345"), "gradconnection", TODAY)
        assert job.source_ids == "gradconnection:12345"

    def test_no_title_is_dropped(self):
        assert to_job(self._listing(title="  "), "gradconnection", TODAY) is None

    def test_no_identity_at_all_is_dropped(self):
        listing = ParsedListing(title="Intern", company="", url="")
        assert to_job(listing, "gradconnection", TODAY) is None

    def test_closing_date_survives(self):
        job = to_job(self._listing(closing_date=date(2026, 9, 1)), "gradconnection", TODAY)
        assert job.closing_date == date(2026, 9, 1)


class TestDatesFallThrough:
    def test_an_impossible_numeric_date_does_not_end_the_search(self):
        """US-order "9/30/2026" is day 9 of month 30. That used to return None
        on the spot, and the spelled-out date beside it was never tried."""
        from src.parsers.base import parse_closing_date

        text = "Apply by 9/30/2026 - applications close 30 September 2026"
        assert parse_closing_date(text, date(2026, 9, 19)) == date(2026, 9, 30)

    def test_a_valid_numeric_date_is_still_taken_first(self):
        from src.parsers.base import parse_closing_date

        assert parse_closing_date("closes 05/10/2026", date(2026, 9, 19)) == \
            date(2026, 10, 5)


class TestPostedDates:
    def test_a_posted_date_is_never_in_the_future(self):
        """parse_closing_date rolls a year-less date FORWARD -- right for a
        deadline, and it made "Posted on 3 Aug", read in September, a listing
        posted eleven months from now."""
        from src.parsers.base import parse_closing_date, parse_posted_date

        today = date(2026, 9, 19)
        assert parse_closing_date("3 Aug", today) == date(2027, 8, 3)
        assert parse_posted_date("3 Aug", today) == date(2026, 8, 3)

    def test_a_recent_or_explicit_date_is_untouched(self):
        from src.parsers.base import parse_posted_date

        today = date(2026, 9, 19)
        assert parse_posted_date("17 Sep", today) == date(2026, 9, 17)
        assert parse_posted_date("3 Aug 2025", today) == date(2025, 8, 3)
        assert parse_posted_date("", today) is None
