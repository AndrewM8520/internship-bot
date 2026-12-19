from datetime import date

import pytest

from src.models import Job
from src.store import COMPUTED_COLUMNS, USER_COLUMNS, Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "test.db")
    yield s
    s.close()


def _job(**kw) -> Job:
    base = dict(
        title="Engineering Intern",
        company="Arup",
        company_norm="arup",
        title_norm="engineering intern",
        location="Sydney",
        location_bucket="sydney_metro",
        source="adzuna",
        all_sources="adzuna",
        source_ids="adzuna:1",
        norm_version=1,
        first_seen=date(2026, 8, 1),
        last_seen=date(2026, 8, 1),
        score=0.5,
    )
    base.update(kw)
    return Job(**base)


def test_user_columns_are_excluded_from_the_update_allowlist():
    # Structural guarantee, not a matter of discipline.
    assert USER_COLUMNS.isdisjoint(COMPUTED_COLUMNS)
    assert "status" not in COMPUTED_COLUMNS
    assert "applied_date" not in COMPUTED_COLUMNS
    assert "notes" not in COMPUTED_COLUMNS
    assert "id" not in COMPUTED_COLUMNS
    assert "first_seen" not in COMPUTED_COLUMNS


def test_insert_and_read_roundtrip(store):
    job = _job()
    store.insert(job)
    store.conn.commit()

    got = store.get(job.id)
    assert got.title == "Engineering Intern"
    assert got.first_seen == date(2026, 8, 1)
    assert got.status == "new"
    assert got.salary_is_estimated is False


def test_rerun_never_clobbers_user_owned_columns(store):
    """The core guarantee of docs/plan.md s7."""
    job = _job()
    store.insert(job)
    store.conn.commit()

    # User edits the row (as they would from the sheet, or sqlite directly).
    store.conn.execute(
        "UPDATE jobs SET status='applied', applied_date='2026-08-05', "
        "notes='rang the hiring manager' WHERE id=?",
        (job.id,),
    )
    store.conn.commit()

    # Pipeline re-runs and rewrites every computed field.
    refreshed = _job(score=0.99, score_reason="eligible; sydney", last_seen=date(2026, 8, 9))
    refreshed.id = job.id
    refreshed.status = "new"            # what the pipeline would naively carry
    refreshed.notes = ""
    refreshed.applied_date = None
    store.update_computed(refreshed)
    store.conn.commit()

    got = store.get(job.id)
    assert got.status == "applied"                      # survived
    assert got.applied_date == date(2026, 8, 5)         # survived
    assert got.notes == "rang the hiring manager"       # survived
    assert got.score == 0.99                            # refreshed
    assert got.score_reason == "eligible; sydney"       # refreshed
    assert got.last_seen == date(2026, 8, 9)            # refreshed


def test_norm_migration_preserves_ids_and_user_data(store):
    job = _job(
        company="Arup Australia Pty Ltd",
        company_norm="arup australia pty ltd",   # as produced by an older version
        title="Engineering Intern (Sydney)",
        title_norm="engineering intern sydney",
        norm_version=0,
    )
    store.insert(job)
    store.conn.execute(
        "UPDATE jobs SET status='shortlisted', notes='keep me' WHERE id=?", (job.id,)
    )
    store.conn.commit()
    original_id = job.id

    migrated = store.migrate_norms(current_version=1)
    assert migrated == 1

    got = store.get(original_id)
    assert got is not None, "the id must survive a normalisation change"
    assert got.id == original_id
    assert got.company_norm == "arup"
    assert got.title_norm == "engineering intern"
    assert got.norm_version == 1
    assert got.status == "shortlisted"
    assert got.notes == "keep me"


def test_migration_never_downgrades_a_location_it_cannot_recompute(store):
    """src/ingest/adzuna.py normalises from the STRUCTURED area array
    ("Australia, Victoria, Stonnington Area, South Yarra") but stores the
    display name ("South Yarra, Stonnington Area") in `location`. Re-deriving
    from the stored text alone finds no state at all.

    On the live store an unguarded migration moved 180 rows from other_state
    to unknown -- changing their location score, and their dedup
    compatibility, with no listing having changed. A migration may improve a
    value; it may never destroy one it cannot recompute.
    """
    job = _job(norm_version=0)
    job.location = "South Yarra, Stonnington Area"      # no state in the text
    job.location_city, job.location_state, job.location_bucket = (
        "melbourne", "vic", "other_state"
    )
    store.insert(job)
    store.conn.commit()

    assert store.migrate_norms(1) == 1

    got = store.get(job.id)
    assert got.location_bucket == "other_state"
    assert got.location_state == "vic"
    assert got.norm_version == 1


def test_migration_still_takes_a_location_it_can_recompute(store):
    """The guard must not freeze a genuinely stale value in place."""
    job = _job(norm_version=0)
    job.location = "Sydney NSW"
    job.location_city, job.location_state, job.location_bucket = ("", "", "unknown")
    store.insert(job)
    store.conn.commit()

    store.migrate_norms(1)

    assert store.get(job.id).location_bucket == "sydney_metro"


def test_migration_never_moves_an_adzuna_row_to_another_state(store):
    """"Ulverstone, Central Coast" is Tasmania in Adzuna's area array and the
    NSW Central Coast as display text. The v4 migration moved that casual job
    into the digest as commutable."""
    job = _job(norm_version=0, title="Production Operator (Casual) - Ulverstone")
    job.location = "Ulverstone, Central Coast"
    job.location_city, job.location_state, job.location_bucket = (
        "devonport", "tas", "other_state"
    )
    store.insert(job)
    store.conn.commit()

    store.migrate_norms(1)

    got = store.get(job.id)
    assert (got.location_state, got.location_bucket) == ("tas", "other_state")


def test_migration_still_moves_a_row_whose_text_is_the_whole_location(store):
    """An email source stores the text it parsed, so a better rule over that
    text is an improvement and is taken."""
    job = _job(norm_version=0, source="seek", all_sources="seek",
               source_ids="seek:1")
    job.location = "Geelong VIC"
    job.location_city, job.location_state, job.location_bucket = (
        "", "nsw", "nsw_regional"
    )
    store.insert(job)
    store.conn.commit()

    store.migrate_norms(1)

    assert store.get(job.id).location_state == "vic"


def test_migration_is_idempotent(store):
    store.insert(_job(norm_version=0))
    store.conn.commit()
    assert store.migrate_norms(1) == 1
    assert store.migrate_norms(1) == 0


def test_merge_keeps_older_identity_and_rescues_user_data(store):
    keep = _job(source_ids="adzuna:1", all_sources="adzuna", first_seen=date(2026, 7, 1))
    drop = _job(source_ids="seek:99", all_sources="seek", first_seen=date(2026, 8, 1))
    store.insert(keep)
    store.insert(drop)
    store.conn.execute(
        "UPDATE jobs SET status='applied', notes='from the dupe' WHERE id=?", (drop.id,)
    )
    store.conn.commit()

    drop_reloaded = store.get(drop.id)
    store.merge(keep, drop_reloaded)

    assert store.count() == 1
    got = store.get(keep.id)
    assert got is not None
    assert got.source_id_set == {"adzuna:1", "seek:99"}
    assert got.all_source_set == {"adzuna", "seek"}
    assert got.first_seen == date(2026, 7, 1)
    assert got.status == "applied"          # rescued rather than discarded
    assert got.notes == "from the dupe"


def test_merge_does_not_overwrite_existing_user_data(store):
    keep = _job(source_ids="adzuna:1")
    drop = _job(source_ids="seek:99")
    store.insert(keep)
    store.insert(drop)
    store.conn.execute("UPDATE jobs SET status='rejected', notes='mine' WHERE id=?", (keep.id,))
    store.conn.execute("UPDATE jobs SET status='applied', notes='theirs' WHERE id=?", (drop.id,))
    store.conn.commit()

    store.merge(store.get(keep.id), store.get(drop.id))

    got = store.get(keep.id)
    assert got.status == "rejected"
    assert got.notes == "mine"


def test_a_merged_status_keeps_the_day_i_said_it(store):
    """`not yet` is timed from status_date, and a missing date reads as "this
    year" -- so a status rescued WITHOUT its date was held for ever."""
    from src.surfacing import is_held

    keep = _job(source_ids="adzuna:1")
    drop = _job(source_ids="seek:99")
    store.insert(keep)
    store.insert(drop)
    store.set_user_columns(drop.id, status="not_yet", when=date(2026, 9, 29))
    store.conn.commit()

    store.merge(store.get(keep.id), store.get(drop.id))

    got = store.get(keep.id)
    assert (got.status, got.status_date) == ("not_yet", date(2026, 9, 29))
    assert is_held(got, date(2026, 12, 31))
    assert not is_held(got, date(2027, 1, 1))       # the hold ends with the year


def test_a_merge_carries_what_i_have_already_been_shown(store):
    """alerts_sent is keyed on the job id. Left behind on the dropped row,
    a listing a digest had shown came back as never seen."""
    keep = _job(source_ids="adzuna:1")
    drop = _job(source_ids="seek:99")
    store.insert(keep)
    store.insert(drop)
    store.record_alert(drop.id, date(2026, 8, 8), "digest")
    store.record_alert(drop.id, date(2026, 8, 9), "urgent")
    store.record_alert(keep.id, date(2026, 8, 1), "urgent")    # both halves alerted

    store.merge(store.get(keep.id), store.get(drop.id))

    assert keep.id in store.already_alerted("digest")
    assert keep.id in store.already_alerted("urgent")
    left = store.conn.execute(
        "SELECT COUNT(*) FROM alerts_sent WHERE job_id = ?", (drop.id,)
    ).fetchone()[0]
    assert left == 0


def test_a_merge_folds_the_listing_the_way_a_fresh_sighting_does(store):
    """The survivor is as recently seen as its newer half -- aging is keyed
    on last_seen -- and keeps the full description and the deadline wherever
    they were."""
    keep = _job(source_ids="adzuna:1", last_seen=date(2026, 8, 1), url="",
                description="A long teaser that runs on and on and on.")
    drop = _job(source_ids="watchlist:arup:R1", all_sources="watchlist",
                first_seen=date(2026, 8, 20), last_seen=date(2026, 9, 15),
                url="https://example.com/r1", description="The full ad.",
                description_is_complete=True, closing_date=date(2026, 10, 1))
    store.insert(keep)
    store.insert(drop)
    store.conn.commit()

    store.merge(store.get(keep.id), store.get(drop.id))

    got = store.get(keep.id)
    assert got.first_seen == date(2026, 8, 1)
    assert got.last_seen == date(2026, 9, 15)
    assert got.url == "https://example.com/r1"
    assert (got.description, got.description_is_complete) == ("The full ad.", True)
    assert got.closing_date == date(2026, 10, 1)


def test_alerted_pairs_matches_on_the_prefix_only(store):
    job = _job()
    store.insert(job)
    for kind in ("urgent", "urgent-2026-10-01", "back-2027", "digest"):
        store.record_alert(job.id, date(2026, 10, 2), kind)
    assert store.alerted_pairs("urgent") == {
        (job.id, "urgent"), (job.id, "urgent-2026-10-01")}
    assert store.alerted_pairs("back-") == {(job.id, "back-2027")}


def test_update_scores_touches_only_the_score_columns(store):
    """A rescore must not be able to make a listing look recently seen --
    aging is keyed on last_seen -- or to touch anything the user typed."""
    job = _job(last_seen=date(2026, 8, 1), description="original")
    store.insert(job)
    store.set_user_columns(job.id, status="shortlisted", notes="call them")
    before = store.get(job.id)

    assert store.update_scores([(job.id, 61.5, "because")]) == 1
    after = store.get(job.id)

    assert (after.score, after.score_reason) == (61.5, "because")
    for column in ("last_seen", "first_seen", "description", "status", "notes",
                   "title", "closing_date", "eligibility_verdict"):
        assert getattr(after, column) == getattr(before, column), column


def test_the_store_is_in_wal_mode(store):
    """Ingest and digest are separate processes that can overlap after a
    catch-up boot; in rollback-journal mode that is "database is locked"."""
    mode = store.conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_reclean_titles_cuts_a_stored_title_to_its_first_line(store):
    glued = _job(title="2026 Robotics Engineer Intern\n\nAnduril Industries · Sydney, NSW",
                 title_norm="junk", source_ids="linkedin:1")
    fine = _job(title="Engineering Cadet", source_ids="linkedin:2")
    store.insert(glued)
    store.insert(fine)

    assert store.reclean_titles() == 1
    after = store.get(glued.id)
    assert after.title == "2026 Robotics Engineer Intern"
    assert after.title_norm == "2026 robotics engineer intern" or "robotics" in after.title_norm
    assert store.get(fine.id).title == "Engineering Cadet"
    assert store.reclean_titles() == 0                      # idempotent
