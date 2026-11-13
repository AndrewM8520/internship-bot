"""A replay re-parses what a PAST run saw, so that is when its listings were
seen. Stamping today was harmless until listings started aging on last_seen;
from then on, replaying an old cache against the real store would have reset
the age of every row in it."""

import json
from datetime import date

from src.ingest import run_date


def test_run_id_is_read_as_a_sydney_local_date():
    # 01:59 UTC on the 19th is 11:59 on the 19th in Sydney...
    assert run_date("20260919T015943Z", date(2000, 1, 1)) == date(2026, 9, 19)
    # ...and 21:30 UTC on the 18th is 07:30 on the 19th, when the timer fires.
    assert run_date("20260918T213000Z", date(2000, 1, 1)) == date(2026, 9, 19)


def test_an_unreadable_run_id_falls_back():
    assert run_date("not-a-run", date(2026, 1, 2)) == date(2026, 1, 2)
    assert run_date(None, date(2026, 1, 2)) == date(2026, 1, 2)


def test_adzuna_replay_stamps_the_cached_runs_date(tmp_path, monkeypatch):
    from src.config import Config
    from src.ingest import adzuna

    run = tmp_path / "20260801T000000Z"
    run.mkdir()
    (run / "q.json").write_text(json.dumps({"results": [{
        "id": "1", "title": "Engineering Intern",
        "company": {"display_name": "Arup"},
        "location": {"display_name": "Sydney", "area": ["Australia", "New South Wales", "Sydney"]},
        "redirect_url": "https://www.adzuna.com.au/details/1",
        "description": "x", "created": "2026-07-30T00:00:00Z",
    }]}), encoding="utf-8")
    monkeypatch.setattr(adzuna, "RAW_DIR", tmp_path)

    jobs, stats = adzuna.fetch(Config({}), replay=True)
    assert stats.replayed_from == "20260801T000000Z"
    assert [j.last_seen for j in jobs] == [date(2026, 8, 1)]
    assert [j.first_seen for j in jobs] == [date(2026, 8, 1)]


def test_the_newest_cached_run_is_the_last_run_id(tmp_path):
    from src.ingest import new_run_id, newest_run

    assert newest_run(tmp_path / "never-created") is None
    assert newest_run(tmp_path) is None
    for name in ("20260801T000000Z", "20261018T064946Z", "20260925T024726Z"):
        (tmp_path / name).mkdir()
    (tmp_path / "20991231T000000Z.txt").write_text("a file is not a run")
    assert newest_run(tmp_path) == "20261018T064946Z"
    # A new run id sorts after every older one and reads back as a date.
    assert new_run_id() > "20261018T064946Z"
    assert run_date(new_run_id(), date(2000, 1, 1)) != date(2000, 1, 1)
