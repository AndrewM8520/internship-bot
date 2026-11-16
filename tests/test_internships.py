"""Internships first, and for longer (DECIDED 2026-11-17).

His request: "sort the digest email into internships and non internships,
and add some slight priority to the internships (they could stay longer or
something like that)". Two things follow from it and both are tested here:

  * every email is in two parts, internships (role level `student`) then the
    other work (`entry`), each running the same sections;
  * an internship's clock runs `internships.age_stretch` times slower -- in
    the recency and freshness score, in when it is hidden, and in how long
    the new-listings email calls it new.
"""

from datetime import date, timedelta

import pytest

from src.config import Config, load_config
from src.digest import (
    INTERNSHIPS,
    OTHER_WORK,
    build,
    build_fresh,
    render_html,
    render_text,
)
from src.models import Job
from src.score import Scorer
from src.store import Store
from src.surfacing import age_stretch, is_internship, is_live, is_stale

TODAY = date(2026, 11, 17)


def _ago(days: int) -> date:
    return TODAY - timedelta(days=days)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "internships.db")
    yield s
    s.close()


def _config(**internships) -> Config:
    return Config({
        "digest": {"caps": {"open": 10, "soft": 10, "unknown": 4, "closing": 15,
                            "earlier": 10, "shortlisted": 15, "back": 15},
                   "fresh": {"max_age_days": 7, "cap": 4}},
        "internships": internships,
    })


_n = 0


def add(store, **kw) -> Job:
    global _n
    _n += 1
    base = dict(
        title="Engineering Intern", company=f"Employer {_n}",
        company_norm=f"employer {_n}", title_norm="engineering intern",
        location="Sydney", location_bucket="sydney_metro", source="adzuna",
        all_sources="adzuna", source_ids=f"adzuna:{_n}", norm_version=1,
        first_seen=TODAY, last_seen=TODAY, score=50.0,
        eligibility_verdict="unknown", url=f"https://example.com/{_n}",
        role_level="student", relevance="relevant",
    )
    base.update(kw)
    job = Job(**base)
    store.insert(job)
    store.conn.commit()
    return job


def casual(store, **kw) -> Job:
    kw.setdefault("title", "Workshop Assistant (Casual)")
    return add(store, role_level="entry", **kw)


# -- the split ---------------------------------------------------------------

def test_an_internship_is_the_student_role_level_and_nothing_else():
    assert is_internship(Job(title="x", role_level="student"))
    assert not is_internship(Job(title="x", role_level="entry"))


def test_internships_come_first_whatever_the_other_work_scores(store):
    casual(store, title="Casual Lab Assistant", score=99.0)
    add(store, title="Mechatronics Intern", score=10.0)
    digest = build(store, _config(), today=TODAY, since=None)

    shown = [(s.part, s.key, [j.title for j in s.jobs])
             for s in digest.sections if s.jobs]
    assert shown == [
        (INTERNSHIPS, "unknown", ["Mechatronics Intern"]),
        (OTHER_WORK, "unknown", ["Casual Lab Assistant"]),
    ]
    text = render_text(digest)
    assert (text.index("INTERNSHIPS AND STUDENT PROGRAMS")
            < text.index("Mechatronics Intern")
            < text.index("OTHER WORK: CASUAL, PART-TIME AND JUNIOR ROLES")
            < text.index("Casual Lab Assistant"))
    html = render_html(digest)
    assert (html.index("Internships and student programs")
            < html.index("Mechatronics Intern")
            < html.index("Other work: casual, part-time and junior roles")
            < html.index("Casual Lab Assistant"))


def test_a_part_with_nothing_in_it_gets_no_heading(store):
    add(store)
    text = render_text(build(store, _config(), today=TODAY, since=None))
    assert "INTERNSHIPS AND STUDENT PROGRAMS" in text
    assert "OTHER WORK" not in text


def test_every_section_is_split_not_only_the_new_ones(store):
    closing = dict(closing_date=TODAY + timedelta(days=2))
    add(store, title="Closing Intern", **closing)
    casual(store, title="Closing Casual", **closing)
    digest = build(store, _config(), today=TODAY, since=None)
    assert [(s.part, s.key) for s in digest.sections if s.jobs] == [
        (INTERNSHIPS, "closing"), (OTHER_WORK, "closing"),
    ]


def test_the_other_part_gets_a_share_of_each_cap_and_says_what_it_left_out(store):
    for i in range(6):
        add(store, score=50.0 - i)
        casual(store, score=90.0 - i)
    digest = build(store, _config(other_cap_share=0.5), today=TODAY, since=None)
    interns, other = [s for s in digest.sections if s.key == "unknown"]
    assert (interns.part, len(interns.jobs), interns.hidden) == (INTERNSHIPS, 4, 2)
    assert (other.part, len(other.jobs), other.hidden) == (OTHER_WORK, 2, 4)


def test_the_other_part_is_never_capped_to_nothing(store):
    casual(store)
    digest = build(store, _config(other_cap_share=0.0), today=TODAY, since=None)
    assert len(digest.rendered_ids) == 1


def test_the_new_listings_email_is_split_the_same_way(store):
    casual(store, title="Casual Lab Assistant", score=99.0)
    add(store, title="Mechatronics Intern", score=10.0)
    digest = build_fresh(store, _config(), today=TODAY)
    assert [(s.part, [j.title for j in s.jobs]) for s in digest.sections] == [
        (INTERNSHIPS, ["Mechatronics Intern"]),
        (OTHER_WORK, ["Casual Lab Assistant"]),
    ]
    assert digest.subject == "[internships] 2 new listings"


def test_the_new_listings_subject_counts_what_both_parts_left_out(store):
    for _ in range(5):
        add(store)                  # cap 4 -> 1 left out
        casual(store)               # cap 2 -> 3 left out
    digest = build_fresh(store, _config(), today=TODAY)
    assert digest.subject == "[internships] 6 new listings (+4 more on Saturday)"


# -- the slower clock --------------------------------------------------------

def test_no_setting_means_no_difference():
    assert age_stretch(Config({})) == 1.0
    assert age_stretch(Config({"internships": {"age_stretch": 0}})) == 1.0
    assert age_stretch(load_config()) == 1.5


def test_an_undated_internship_is_hidden_later_than_other_work():
    intern = Job(title="x", role_level="student", relevance="relevant",
                 eligibility_verdict="unknown", last_seen=_ago(60))
    other = Job(title="x", role_level="entry", relevance="relevant",
                eligibility_verdict="unknown", last_seen=_ago(60))
    assert not is_stale(intern, TODAY, 45, 1.5)       # 45 * 1.5 = 67.5
    assert is_stale(other, TODAY, 45, 1.5)
    assert is_live(intern, TODAY, 45, 1.5) and not is_live(other, TODAY, 45, 1.5)
    # ... and not for ever.
    intern.last_seen = _ago(68)
    assert is_stale(intern, TODAY, 45, 1.5)
    # Without the stretch the two are treated alike.
    assert is_stale(intern, TODAY, 45) and is_stale(other, TODAY, 45)


def test_an_internship_is_new_for_longer_in_the_new_listings_email(store):
    add(store, title="Nine Day Intern", first_seen=_ago(9))
    casual(store, title="Nine Day Casual", first_seen=_ago(9))
    add(store, title="Eleven Day Intern", first_seen=_ago(11))
    digest = build_fresh(store, _config(age_stretch=1.5), today=TODAY)
    assert [j.title for s in digest.sections for j in s.jobs] == ["Nine Day Intern"]


def _factor(name: str, **kw):
    """Against the real config.yaml: the steps are his, and so is the 1.5."""
    scorer = Scorer(load_config(), today=TODAY)
    base = dict(title="Engineering Intern", company="Arup", company_norm="arup",
                location_bucket="sydney_metro", source="adzuna",
                eligibility_verdict="unknown")
    base.update(kw)
    result = scorer.score(Job(**base))
    return next(f for f in result.factors if f.name == name), result


@pytest.mark.parametrize("age, intern_points, other_points", [
    (3, 15.0, 15.0),
    (4, 15.0, 10.5),        # 3 * 1.5 = 4.5
    (9, 10.5, 6.0),         # 7 * 1.5 = 10.5
    (21, 6.0, 2.25),        # 14 * 1.5 = 21
    (30, 2.25, 0.0),        # 21 * 1.5 = 31.5
    (32, 0.0, 0.0),
])
def test_recency_lasts_longer_for_an_internship(age, intern_points, other_points):
    _, intern = _factor("recency", role_level="student", first_seen=_ago(age),
                        last_seen=TODAY)
    _, other = _factor("recency", role_level="entry", first_seen=_ago(age),
                       last_seen=TODAY)
    assert intern.points["recency"] == pytest.approx(intern_points)
    assert other.points["recency"] == pytest.approx(other_points)


def test_the_reason_says_when_the_slower_clock_earned_the_points():
    factor, result = _factor("recency", role_level="student",
                             first_seen=_ago(9), last_seen=TODAY)
    assert factor.detail == "listed 9d ago, internships stay new longer"
    assert "internships stay new longer" in result.reason
    # Inside the ordinary step it earned nothing extra, so it says nothing.
    plain, _ = _factor("recency", role_level="student", first_seen=_ago(2),
                       last_seen=TODAY)
    assert plain.detail == "listed 2d ago"


def test_an_unseen_internship_is_aged_later():
    kw = dict(first_seen=_ago(90), last_seen=_ago(30))
    intern, _ = _factor("freshness", role_level="student", **kw)
    other, _ = _factor("freshness", role_level="entry", **kw)
    assert not intern.applicable                # 21 * 1.5 = 31.5 not reached
    assert other.applicable and other.value == -0.5
