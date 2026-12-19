"""Four decisions from the 2026-11-17 review, each my call.

  * full-time junior roles are filed (src/rolelevel.py);
  * an interstate role is shown only if it says it pays for the move
    (src/surfacing.py:needs_unpaid_move);
  * `open` inferred from a fully-read, silent listing is shown as what it is
    (src/digest.py:inferred_open);
  * two misreads the first full LinkedIn texts exposed (config.yaml
    eligibility).
"""

from datetime import date

import pytest

from src.config import Config, load_config
from src.digest import build, inferred_open, render_html, render_text, verdict_label
from src.eligibility import EligibilityClassifier
from src.models import Job
from src.rolelevel import RoleLevelClassifier
from src.store import Store
from src.surfacing import is_surfaced, needs_unpaid_move

TODAY = date(2026, 11, 17)
CONFIG = load_config()
ROLE = RoleLevelClassifier(CONFIG)
ELIGIBILITY = EligibilityClassifier(CONFIG, today=TODAY)


# -- full-time junior roles --------------------------------------------------

@pytest.mark.parametrize("title", [
    "Junior Network Engineer",
    "Junior Full Stack Engineer - Hybrid",
    "Graduate / Junior Embedded Software Engineer",
    "Mechanical or Electrical Engineer Graduate/Junior",
    "Entry level Field Service Engineer",
    "Jnr Developer",
])
def test_a_full_time_junior_role_is_filed_as_graduate_work(title):
    result = ROLE.classify(title)
    assert result.level == "graduate"
    assert "full-time junior role" in result.evidence


@pytest.mark.parametrize("title, description, level", [
    # Another entry word names work a first-year can do.
    ("Junior Workshop Assistant", "", "entry"),
    ("Junior Civil Draftsperson", "", "entry"),
    ("Junior Process Engineer (Part-Time)", "", "entry"),
    ("Junior Lab Hand - Casual", "", "entry"),
    # A board vouching for it as casual or student work.
    ("Junior Project Engineer", "Casual and part-time listing from Seek", "entry"),
    ("Junior Engineer", "Open to international students listing from MQ", "entry"),
    # Stronger title signals are untouched.
    ("Junior Engineering Intern", "", "student"),
    ("Senior Junior-Program Lead", "", "professional"),
    ("Manufacturing Assistant", "", "entry"),
])
def test_what_the_junior_rule_leaves_alone(title, description, level):
    assert ROLE.classify(title, description).level == level


# -- interstate --------------------------------------------------------------

def _job(**kw) -> Job:
    base = dict(title="Engineering Intern", eligibility_verdict="unknown",
                role_level="student", relevance="relevant",
                location_bucket="sydney_metro")
    base.update(kw)
    return Job(**base)


def test_an_interstate_role_is_shown_only_if_it_pays_for_the_move():
    assert not is_surfaced(_job(location_bucket="other_state"))
    assert not is_surfaced(_job(location_bucket="other_state",
                                relocation_support="refused"))
    assert is_surfaced(_job(location_bucket="other_state",
                            relocation_support="provided"))


@pytest.mark.parametrize("bucket", ["sydney_metro", "nsw_regional", "national", "unknown"])
def test_only_another_state_is_a_move(bucket):
    job = _job(location_bucket=bucket)
    assert not needs_unpaid_move(job)
    assert is_surfaced(job)


# -- open, said and inferred -------------------------------------------------

def _classify(title: str, text: str, complete: bool = True):
    return ELIGIBILITY.classify(text, text_is_complete=complete, title=title)


def test_a_fully_read_silent_listing_is_open_with_low_confidence():
    """The rule the label depends on: silence is `low`, a statement is not."""
    silent = _classify("Engineering Intern", "Join our team and build things.")
    said = _classify("Engineering Intern", "Open to students of all year levels.")
    assert (silent.verdict, silent.confidence) == ("open", "low")
    assert said.verdict == "open" and said.confidence != "low"


def test_the_two_kinds_of_open_get_their_own_sections_and_words(tmp_path):
    store = Store(tmp_path / "open.db")
    common = dict(company="Arup", company_norm="arup", location="Sydney",
                  location_bucket="sydney_metro", source="linkedin",
                  all_sources="linkedin", norm_version=1, first_seen=TODAY,
                  last_seen=TODAY, score=50.0, role_level="student",
                  relevance="relevant", eligibility_verdict="open")
    store.insert(Job(title="Said So Intern", title_norm="said so intern",
                     source_ids="linkedin:1", url="https://example.com/1",
                     eligibility_confidence="high", **common))
    store.insert(Job(title="Silent Intern", title_norm="silent intern",
                     source_ids="linkedin:2", url="https://example.com/2",
                     eligibility_confidence="low", **common))
    store.conn.commit()
    digest = build(store, Config({}), today=TODAY, since=None)
    shown = {s.key: [j.title for j in s.jobs] for s in digest.sections if s.jobs}
    assert shown == {"open": ["Said So Intern"], "read": ["Silent Intern"]}
    text = render_text(digest)
    assert text.index("Said So Intern") < text.index("Silent Intern")
    # The words are the section's heading; its rows do not repeat them
    # (issue #3, row_verdict_label).
    assert "NEW, READ IN FULL: NO YEAR REQUIREMENT" in text
    assert "New, read in full: no year requirement" in render_html(digest)
    assert "full listing read, no year requirement in it" not in text
    store.close()


def test_the_label_never_claims_more_than_was_read():
    assert verdict_label(_job(eligibility_verdict="open",
                              eligibility_confidence="high")) == "open to your year level"
    silent = _job(eligibility_verdict="open", eligibility_confidence="low")
    assert inferred_open(silent)
    assert "open to your year level" not in verdict_label(silent)


# -- what the first full texts were misread as -------------------------------

def test_a_list_of_everyone_welcome_is_not_a_graduates_only_listing():
    result = _classify(
        "Defence Industry Pathway Program Traineeship",
        "Whether you are a school leaver, recently graduated, transitioning "
        "into a new career, or seeking your next change, this is your "
        "opportunity.")
    assert result.verdict != "graduates_only"


def test_recent_graduates_stated_plainly_still_files():
    result = _classify("Engineering Intern",
                       "This role is for recent graduates of an engineering degree.")
    assert result.verdict == "graduates_only"


@pytest.mark.parametrize("text", [
    "Must be an Engineering undergraduate student completing at least third "
    "year studies with an interest in medical devices.",
    "Open to students in third year or above.",
    "You are in at least your 3rd year of an engineering degree.",
])
def test_a_floor_of_third_year_is_not_for_a_first_year(text):
    assert _classify("Engineering Interns", text).verdict == "penultimate_only"


def test_a_bare_mention_of_third_year_is_not_a_floor():
    result = _classify("Engineering Intern",
                       "Our third year of running this program. All students welcome.")
    assert result.verdict != "penultimate_only"
