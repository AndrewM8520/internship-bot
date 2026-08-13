from datetime import date

import pytest

from src.ingest.adzuna import _coerce_bool, _coerce_float, parse_job

TODAY = date(2026, 8, 11)


def _raw(**overrides):
    base = {
        "id": "4321",
        "title": "Engineering Intern (Mechatronics)",
        "company": {"display_name": "Arup Australia Pty Ltd"},
        "location": {
            "display_name": "Sydney, New South Wales",
            "area": ["Australia", "New South Wales", "Sydney"],
        },
        "description": "Join our team. Penultimate year preferred but we welcome…",
        "created": "2026-08-04T09:12:33Z",
        "redirect_url": "https://www.adzuna.com.au/land/ad/4321",
        "salary_min": 60000,
        "salary_max": 70000,
        "salary_is_predicted": 0,
    }
    base.update(overrides)
    return base


def test_parse_job_basic_mapping():
    job = parse_job(_raw(), TODAY)
    assert job is not None
    assert job.source_ids == "adzuna:4321"
    assert job.source == "adzuna"
    assert job.company_norm == "arup"
    assert job.title_norm == "engineering intern"
    assert job.location_bucket == "sydney_metro"
    assert job.posted_date == date(2026, 8, 4)
    assert job.first_seen == TODAY


def test_adzuna_never_provides_a_closing_date():
    # Explicitly None, not absent -- scoring drops the factor rather than
    # scoring it zero.
    assert parse_job(_raw(), TODAY).closing_date is None


def test_adzuna_descriptions_are_never_marked_complete():
    # Adzuna only returns a snippet, so the classifier must never infer
    # eligibility from the absence of year-level language.
    assert parse_job(_raw(), TODAY).description_is_complete is False


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, False),
        (1, True),
        ("0", False),      # the string "0" is truthy in Python -- the bug this guards
        ("1", True),
        ("false", False),
        ("true", True),
        (False, False),
        (True, True),
        (None, False),
        ("", False),
    ],
)
def test_salary_is_predicted_coercion(value, expected):
    assert _coerce_bool(value) is expected
    assert parse_job(_raw(salary_is_predicted=value), TODAY).salary_is_estimated is expected


def test_coerce_float_tolerates_junk():
    assert _coerce_float(None) is None
    assert _coerce_float("") is None
    assert _coerce_float("not a number") is None
    assert _coerce_float("60000") == 60000.0
    assert _coerce_float(60000) == 60000.0


def test_parse_job_rejects_records_without_id_or_title():
    assert parse_job(_raw(id=""), TODAY) is None
    assert parse_job(_raw(title=""), TODAY) is None


def test_parse_job_survives_missing_company_and_location():
    job = parse_job({"id": "9", "title": "Workshop Assistant"}, TODAY)
    assert job is not None
    assert job.company == ""
    assert job.company_norm == ""
    assert job.location_bucket == "unknown"
    assert job.salary_min is None


def test_html_entities_and_tags_are_stripped():
    job = parse_job(
        _raw(description="<p>R&amp;D team&nbsp;&mdash; CAD  work</p>"), TODAY
    )
    assert "<p>" not in job.description
    assert "R&D team" in job.description
