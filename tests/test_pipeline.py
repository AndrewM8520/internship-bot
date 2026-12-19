"""End-to-end: cached Adzuna JSON + cached alert mail -> classify -> dedupe ->
score -> store.

Runs the real entrypoint via --replay/--replay-mail, so it exercises the same
code path a live run takes minus the HTTP and the IMAP.
"""

import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest

import run_ingest
from src.ingest import adzuna, gmail
from src.normalise import NORM_VERSION
from src.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "adzuna"
MAIL_FIXTURES = Path(__file__).parent / "fixtures" / "email"


@pytest.fixture
def cached_run(tmp_path, monkeypatch):
    """Point the raw cache at a tmp dir seeded with the fixture responses."""
    raw = tmp_path / "raw"
    (raw / "20260811T000000Z").mkdir(parents=True)
    for src in FIXTURES.glob("*.json"):
        shutil.copy(src, raw / "20260811T000000Z" / src.name)
    monkeypatch.setattr(adzuna, "RAW_DIR", raw)
    return tmp_path


@pytest.fixture
def cached_mail(tmp_path, monkeypatch):
    """Seed the .eml cache so --replay-mail has something to read."""
    mail = tmp_path / "mail" / "20260812T000000Z" / "gradconnection"
    mail.mkdir(parents=True)
    for src in (MAIL_FIXTURES / "gradconnection").glob("*.eml"):
        shutil.copy(src, mail / src.name)
    monkeypatch.setattr(gmail, "MAIL_DIR", tmp_path / "mail")
    return tmp_path


def run(tmp_path, *extra):
    db = str(tmp_path / "jobs.db")
    # --no-watchlist because these fixtures are Adzuna and mail. `--replay`
    # replays cached Adzuna responses only; the careers-page checker has its
    # own --replay-watchlist, and letting it run live here would put a real
    # HTTP request inside every pipeline test.
    code = run_ingest.main(
        ["--replay", "--db", db, "--no-sheet", "--no-watchlist", *extra]
    )
    assert code == 0
    return db


def test_full_pipeline_runs_and_persists(cached_run, capsys):
    db = run(cached_run)
    out = capsys.readouterr().out
    assert "RUN SUMMARY" in out
    assert "ELIGIBILITY DIAGNOSTICS" in out
    assert "0 API calls" in out

    store = Store(db)
    jobs = store.all_jobs()
    store.close()
    assert jobs, "nothing was persisted"
    assert all(j.norm_version == NORM_VERSION for j in jobs)
    assert all(j.source == "adzuna" for j in jobs)


def test_cross_query_duplicate_is_collapsed(cached_run):
    """The same job appears in both fixture query files under one native id."""
    db = run(cached_run)
    store = Store(db)
    matches = [j for j in store.all_jobs() if "adzuna:4900001" in j.source_id_set]
    store.close()
    assert len(matches) == 1


def test_cross_posted_variant_folds_into_one_row(cached_run):
    """'Engineering Intern - Mechatronics' @ Cochlear Limited and
    'Mechatronics Engineering Internship' @ Cochlear are one job."""
    db = run(cached_run)
    store = Store(db)
    cochlear = [j for j in store.all_jobs() if j.company_norm == "cochlear"]
    store.close()
    assert len(cochlear) == 1
    assert cochlear[0].source_id_set == {"adzuna:4900001", "adzuna:4900010"}


def test_second_run_finds_nothing_new(cached_run, capsys):
    """Idempotency: the core dedup proof."""
    db = str(cached_run / "jobs.db")
    run_ingest.main(["--replay", "--db", db, "--no-watchlist"])
    first = capsys.readouterr().out

    run_ingest.main(["--replay", "--db", db, "--no-watchlist"])
    second = capsys.readouterr().out

    assert "0 new" not in first
    assert "0 new" in second, second

    store = Store(db)
    count = store.count()
    store.close()
    assert count == _row_count_after_first_run(first)


def _row_count_after_first_run(output: str) -> int:
    for line in output.splitlines():
        if "store total" in line:
            return int(line.split()[2])
    raise AssertionError("store total not found in output")


def test_user_status_survives_a_rerun(cached_run):
    """docs/plan.md s7's critical rule, exercised through the real entrypoint."""
    db = str(cached_run / "jobs.db")
    run_ingest.main(["--replay", "--db", db, "--no-watchlist"])

    store = Store(db)
    target = store.all_jobs()[0]
    store.conn.execute(
        "UPDATE jobs SET status='applied', applied_date='2026-08-11', "
        "notes='spoke to the hiring manager' WHERE id=?", (target.id,)
    )
    store.conn.commit()
    store.close()

    run_ingest.main(["--replay", "--db", db, "--no-watchlist"])

    store = Store(db)
    got = store.get(target.id)
    store.close()
    assert got is not None, "the row must keep its id across runs"
    assert got.status == "applied"
    assert got.notes == "spoke to the hiring manager"


def test_norm_version_bump_preserves_ids_and_user_data(cached_run):
    """Bump the normalisation version and confirm nothing is orphaned."""
    db = str(cached_run / "jobs.db")
    run_ingest.main(["--replay", "--db", db, "--no-watchlist"])

    store = Store(db)
    before = {j.id: j.title for j in store.all_jobs()}
    target_id = next(iter(before))
    store.conn.execute(
        "UPDATE jobs SET status='shortlisted', notes='keep' WHERE id=?", (target_id,)
    )
    # Simulate rows written by an older normalisation.
    store.conn.execute("UPDATE jobs SET norm_version = 0")
    store.conn.commit()
    store.close()

    run_ingest.main(["--replay", "--db", db, "--no-watchlist"])

    store = Store(db)
    after = {j.id: j.title for j in store.all_jobs()}
    got = store.get(target_id)
    store.close()

    assert set(after) == set(before), "ids must survive a normalisation change"
    assert got.status == "shortlisted"
    assert got.notes == "keep"


def test_snippet_descriptions_never_produce_unevidenced_open(cached_run):
    db = run(cached_run)
    store = Store(db)
    jobs = store.all_jobs()
    store.close()
    for job in jobs:
        assert job.description_is_complete is False, "Adzuna only returns snippets"
        if job.eligibility_verdict == "open":
            assert job.eligibility_evidence, (
                f"{job.title}: `open` from a snippet with no evidence"
            )


def test_estimated_salary_is_flagged_from_the_string_form(cached_run):
    """The fixtures use "1"/"0" strings, as the live API has been seen to."""
    db = run(cached_run)
    store = Store(db)
    jobs = {j.title: j for j in store.all_jobs()}
    store.close()
    cochlear = next(j for j in jobs.values() if j.company_norm == "cochlear")
    assert cochlear.salary_is_estimated is True

    tfnsw = next(j for j in jobs.values() if j.company_norm == "transport for nsw")
    assert tfnsw.salary_is_estimated is False


def test_json_output_is_valid(cached_run, capsys):
    import json

    run(cached_run, "--json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["fetch"]["calls_made"] == 0
    assert payload["jobs"]
    scores = [j["score"] for j in payload["jobs"]]
    assert scores == sorted(scores, reverse=True)


def test_ranking_puts_an_eligible_student_role_above_a_senior_role(cached_run):
    db = run(cached_run)
    store = Store(db)
    jobs = {j.company_norm: j for j in store.all_jobs()}
    store.close()
    assert jobs["cochlear"].score > jobs["ghd"].score
    assert jobs["cochlear"].eligibility_verdict == "open"
    assert jobs["aurecon"].eligibility_verdict == "graduates_only"


def test_graduating_2029_or_later_is_classified_open(cached_run):
    """The case a hardcoded year literal would miss entirely."""
    db = run(cached_run)
    store = Store(db)
    tfnsw = next(j for j in store.all_jobs() if j.company_norm == "transport for nsw")
    store.close()
    assert tfnsw.eligibility_verdict == "open"
    assert "2029" in tfnsw.eligibility_evidence


# --------------------------------------------------------------------------
# Cross-source: the point of Phase 4.
# --------------------------------------------------------------------------

def run_both(tmp_path, *extra):
    db = str(tmp_path / "jobs.db")
    code = run_ingest.main(
        ["--replay", "--replay-mail", "--db", db, "--no-sheet", "--no-watchlist",
         *extra]
    )
    assert code == 0
    return db


def test_mail_and_api_listings_land_in_one_store(cached_run, cached_mail):
    db = run_both(cached_run)
    store = Store(db)
    sources = {j.source for j in store.all_jobs()}
    store.close()
    assert {"adzuna", "gradconnection"} <= sources


def test_the_same_role_from_two_sources_becomes_one_row(cached_run, cached_mail):
    """Adzuna's 'Acoustics Engineering Summer Internship' @ AECOM Australia
    Pty Ltd and SEEK Grad's 'Summer Internship - Acoustics Engineering' @
    AECOM are one job, under two titles and two company spellings."""
    db = run_both(cached_run)
    store = Store(db)
    aecom = [j for j in store.all_jobs() if j.company_norm == "aecom"]
    store.close()

    assert len(aecom) == 2, "AECOM posts two DIFFERENT roles; only one is cross-posted"
    merged = [j for j in aecom if len(j.all_source_set) > 1]
    assert len(merged) == 1, "cross-source duplicate was not collapsed"
    assert merged[0].all_source_set == {"adzuna", "gradconnection"}


def test_email_supplies_the_closing_date_the_api_never_has(cached_run, cached_mail):
    """The acceptance test for this whole phase.

    src/score.py weights closing_urgency at 0.20 -- second heaviest -- and
    Adzuna returns no expiry field at all, so until email ingest existed that
    factor had never once been applicable to anything.
    """
    db = run_both(cached_run)
    store = Store(db)
    merged = next(j for j in store.all_jobs()
                  if j.company_norm == "aecom" and len(j.all_source_set) > 1)
    store.close()

    assert merged.closing_date == date(2026, 8, 13)
    # Applicable, rather than dropped from the weighted sum. Which side of
    # the date today falls on decides the wording, not whether it counted.
    assert "no closing date from this source" not in merged.score_reason
    assert "clos" in merged.score_reason.lower()


def test_a_stated_salary_from_email_overrides_an_estimated_one(
    cached_run, cached_mail
):
    """docs/plan.md s5: never rank an estimated figure as if it were stated.
    Adzuna predicts this one; SEEK Grad prints what the employer published."""
    db = run_both(cached_run)
    store = Store(db)
    merged = next(j for j in store.all_jobs()
                  if j.company_norm == "aecom" and len(j.all_source_set) > 1)
    store.close()
    assert merged.salary_is_estimated is False
    assert (merged.salary_min, merged.salary_max) == (60000.0, 70000.0)


def test_adzuna_only_rows_still_report_the_factor_as_inapplicable(
    cached_run, cached_mail
):
    """Absent is not zero: a missing date is dropped from the weighted sum
    rather than scored as 'closes never', so it never appears as a factor."""
    db = run_both(cached_run)
    store = Store(db)
    ghd = next(j for j in store.all_jobs() if j.company_norm == "ghd")
    store.close()
    assert ghd.closing_date is None
    assert "clos" not in ghd.score_reason.lower()


def test_a_mail_only_listing_is_stored(cached_run, cached_mail):
    db = run_both(cached_run)
    store = Store(db)
    job = next(j for j in store.all_jobs() if j.company_norm == "gradability")
    store.close()
    assert job.source == "gradconnection"
    assert job.description_is_complete is False
    assert job.closing_date == date(2026, 8, 13)


def test_replaying_mail_twice_does_not_duplicate(cached_run, cached_mail):
    db = run_both(cached_run)
    before = Store(db)
    count = before.count()
    before.close()

    run_both(cached_run)
    after = Store(db)
    assert after.count() == count
    after.close()


def test_a_replay_records_no_source_health(cached_run):
    """A replay says nothing about whether a source still works; recording it
    would reset the clock on a real outage."""
    db = run(cached_run)
    store = Store(db)
    try:
        assert store.source_runs() == []
    finally:
        store.close()


def test_a_source_that_is_down_fails_the_unit(cached_run, monkeypatch, capsys):
    """Everything that can break is caught so the run can finish -- and used
    to exit 0, so systemd's OnFailure mail could never fire."""
    from src.ingest.adzuna import FetchStats

    def down(config, replay=False):
        return [], FetchStats(errors=["HTTP 401 Unauthorized"])

    monkeypatch.setattr(run_ingest.adzuna, "fetch", down)
    code = run_ingest.main(["--db", str(cached_run / "jobs.db"), "--no-sheet",
                            "--no-watchlist", "--no-email", "--sources", "adzuna"])
    assert code == 1
    assert "SOURCE DOWN" in capsys.readouterr().err
    store = Store(str(cached_run / "jobs.db"))
    try:
        rows = store.source_runs()
        assert [(r["source"], r["ok"]) for r in rows] == [("adzuna", 0)]
    finally:
        store.close()


def test_an_application_two_weeks_old_gets_a_follow_up_reminder(cached_run, capsys):
    """src/followup.py through the real entrypoint: a mark from two weeks ago
    produces one reminder on the next ingest, and a dry run does not record it."""
    db = str(cached_run / "jobs.db")
    run_ingest.main(["--replay", "--db", db, "--no-watchlist", "--no-sheet", "--no-email"])

    from src import followup
    from src.config import load_config
    store = Store(db)
    # A standard listing: programs (including watchlist employers, which is
    # why the config is passed) run on a 21-day clock, casual on 7.
    config = load_config()
    target = next(j for j in store.all_jobs() if followup.kind_of(j, config) == "standard")
    applied = (date.today() - timedelta(days=15)).isoformat()
    store.conn.execute(
        "UPDATE jobs SET status='applied', applied_date=?, status_date=?, closing_date=NULL "
        "WHERE id=?", (applied, applied, target.id))
    store.conn.commit()
    store.close()
    capsys.readouterr()

    run_ingest.main(["--replay", "--db", db, "--no-watchlist", "--no-sheet",
                     "--dry-run-email"])
    captured = capsys.readouterr()
    assert "follow-up reminder failed" not in captured.err
    assert "[follow up]" in captured.out
    assert target.title in captured.out

    store = Store(db)
    assert target.id not in store.already_alerted("followup")    # dry run
    store.close()
