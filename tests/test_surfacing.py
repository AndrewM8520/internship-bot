"""The read-time predicates the digest, the urgent alert and the `top` tab
share. `is_live` is never stored, so these are about dates, not about rows."""

from datetime import date, timedelta

from src.models import Job
from src.surfacing import days_unseen, is_expired, is_live, is_stale, is_surfaced

TODAY = date(2026, 9, 19)


def mk(**kw) -> Job:
    base = dict(title="Engineering Intern", company="Arup", company_norm="arup",
                eligibility_verdict="unknown", role_level="student",
                relevance="relevant", first_seen=TODAY, last_seen=TODAY)
    base.update(kw)
    return Job(**base)


def test_closing_today_is_not_expired():
    assert not is_expired(mk(closing_date=TODAY), TODAY)
    assert is_expired(mk(closing_date=TODAY - timedelta(days=1)), TODAY)
    assert not is_expired(mk(closing_date=None), TODAY)


def test_only_an_undated_listing_can_be_stale():
    old = TODAY - timedelta(days=90)
    assert is_stale(mk(last_seen=old), TODAY, 45)
    # A future deadline says it is open, however long since anyone saw it.
    assert not is_stale(mk(last_seen=old, closing_date=TODAY + timedelta(days=5)),
                        TODAY, 45)


def test_the_threshold_is_exclusive_and_zero_disables():
    at = mk(last_seen=TODAY - timedelta(days=45))
    over = mk(last_seen=TODAY - timedelta(days=46))
    assert not is_stale(at, TODAY, 45)
    assert is_stale(over, TODAY, 45)
    assert not is_stale(over, TODAY, 0)


def test_a_listing_never_stamped_falls_back_to_first_seen():
    assert days_unseen(mk(last_seen=None, first_seen=TODAY - timedelta(days=3)),
                       TODAY) == 3
    assert days_unseen(mk(last_seen=None, first_seen=None), TODAY) is None
    assert not is_stale(mk(last_seen=None, first_seen=None), TODAY, 45)


def test_a_reseen_listing_comes_back_with_nothing_to_unset():
    """The reason staleness is computed rather than stored."""
    job = mk(last_seen=TODAY - timedelta(days=60))
    assert not is_live(job, TODAY, 45)
    job.last_seen = TODAY
    assert is_live(job, TODAY, 45)


def test_live_still_requires_the_three_gates():
    assert not is_live(mk(role_level="professional"), TODAY, 45)
    assert not is_live(mk(eligibility_verdict="graduates_only"), TODAY, 45)
    assert not is_live(mk(relevance="off_topic"), TODAY, 45)
    assert is_live(mk(), TODAY, 45)


def test_digest_and_top_tab_share_one_predicate():
    """Two copies of "what is worth showing" is how they drift apart."""
    import src.digest
    import src.surfacing

    assert src.digest.is_surfaced is is_surfaced
    assert src.digest.is_live is src.surfacing.is_live
