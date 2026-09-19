"""Rule changes have to reach rows that are already stored.

The classifiers ran only on rows an ingest touched, so a fix reached a few
hundred listings and left the other 2,600 classified under the old rules.
"""

from datetime import date

import pytest

from src.config import Config, load_config
from src.models import Job
from src.reclassify import (
    CLASSIFICATION_COLUMNS,
    META_KEY,
    Classifiers,
    classify_fingerprint,
    reclassify_if_stale,
    reclassify_store,
)
from src.store import USER_COLUMNS, Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "reclassify.db")
    yield s
    s.close()


def add(store, **kw) -> Job:
    base = dict(title="Apprentice Boilermaker", company="Austal",
                company_norm="austal", source="adzuna",
                source_ids=f"adzuna:{kw.get('title', 'x')}",
                first_seen=date(2026, 8, 1), last_seen=date(2026, 8, 1),
                # As the OLD rules left it.
                eligibility_verdict="unknown", role_level="student",
                role_level_evidence='title: "Apprentice"',
                relevance="relevant", relevance_evidence='title: "Boilermaker"')
    base.update(kw)
    job = Job(**base)
    store.insert(job)
    store.conn.commit()
    return job


def test_stored_rows_are_brought_under_the_current_rules(store):
    config = load_config()
    old = add(store)
    broker = add(store, title="Mechanical Engineering Intern",
                 company="Readygrad", company_norm="readygrad",
                 role_level_evidence='title: "Intern"')
    keep = add(store, title="Engineering Cadet", company="Arup", company_norm="arup",
               role_level_evidence='title: "Cadet"', relevance="watchlist",
               relevance_evidence="watchlist employer: arup")

    result = reclassify_store(store, Classifiers.from_config(config))

    assert store.get(old.id).role_level == "apprentice"
    assert store.get(broker.id).relevance == "broker"
    assert store.get(keep.id).role_level == "student"
    assert (result.surfaced_before, result.surfaced_after) == (3, 1)
    assert result.transitions[("role_level", "student", "apprentice")] == 1
    assert result.transitions[("relevance", "relevant", "broker")] == 1
    assert sorted(f[2] for f in result.flips) == ["lost", "lost"]


def test_it_cannot_touch_when_a_row_was_seen_or_what_the_user_typed(store):
    job = add(store)
    store.set_user_columns(job.id, status="shortlisted", notes="rang them")
    reclassify_store(store, Classifiers.from_config(load_config()))
    after = store.get(job.id)
    assert after.last_seen == date(2026, 8, 1)
    assert after.first_seen == date(2026, 8, 1)
    assert (after.status, after.notes) == ("shortlisted", "rang them")
    assert USER_COLUMNS.isdisjoint(CLASSIFICATION_COLUMNS)
    assert "last_seen" not in CLASSIFICATION_COLUMNS
    assert "score" not in CLASSIFICATION_COLUMNS


def test_it_runs_once_then_not_again_until_something_changes(store):
    config = load_config()
    add(store)
    assert reclassify_if_stale(store, config) is not None      # no fingerprint yet
    assert store.get_meta(META_KEY) == classify_fingerprint(config)
    assert reclassify_if_stale(store, config) is None
    assert reclassify_if_stale(store, config, force=True) is not None


def test_a_config_edit_changes_the_fingerprint():
    """CLAUDE.md: retuning should not need a code change. So a lexicon edit
    in config.yaml must trigger the pass; a code-only version would miss it."""
    base = {"brokers": {"names": ["readygrad"]}}
    more = {"brokers": {"names": ["readygrad", "gradability"]}}
    assert classify_fingerprint(Config(base)) != classify_fingerprint(Config(more))
    # ...and something no classifier reads does not.
    assert classify_fingerprint(Config({**base, "digest": {"caps": {"open": 3}}})) == \
        classify_fingerprint(Config(base))


def test_a_rules_version_bump_changes_the_fingerprint(monkeypatch):
    import src.rolelevel

    config = Config({})
    before = classify_fingerprint(config)
    monkeypatch.setattr(src.rolelevel, "RULES_VERSION", src.rolelevel.RULES_VERSION + 1)
    assert classify_fingerprint(config) != before
