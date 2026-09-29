"""`not yet`: "wrong year group", which is not the same as "not interested".

Measured on the first week of marks (2026-09-26..28): five marks, four of
them skips, every one on a listing the eligibility classifier had called
`unknown` from a teaser. He was declining them because they wanted a later
year -- and `skip` hides a listing for good, next year's round of the same
program included. `not yet` hides it for the calendar year it was said in and
then offers it again.
"""

from datetime import date, timedelta

import pytest

from src import marks
from src.config import Config
from src.dedupe import reconcile
from src.digest import (
    back_kind, build, record_shown, render_html, render_text, urgent_candidates,
)
from src.models import Job
from src.store import COMPUTED_COLUMNS, USER_COLUMNS, Store
from src.surfacing import is_back, is_held

MARKED = date(2026, 9, 28)
SAME_YEAR = date(2026, 12, 31)
NEXT_YEAR = date(2027, 3, 6)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "notyet.db")
    yield s
    s.close()


@pytest.fixture
def config():
    return Config({"digest": {"closing_within_days": 7, "group_min": 3,
                              "hide_after_days_unseen": 45}})


def add(store, **kw) -> Job:
    base = dict(
        title="Engineering Vacation Program", company="KPMG", company_norm="kpmg",
        title_norm="engineering vacation program", location="Sydney",
        location_bucket="sydney_metro", source="prosple", all_sources="prosple",
        source_ids=f"prosple:{len(store.all_jobs())}", norm_version=1,
        first_seen=MARKED, last_seen=MARKED, score=50.0,
        eligibility_verdict="unknown", url="https://example.com/job",
        role_level="student", relevance="relevant",
    )
    base.update(kw)
    job = Job(**base)
    store.insert(job)
    store.conn.commit()
    return job


def mark(store, job, word="notyet", when=MARKED):
    return marks.apply(store, marks.parse(f"{word} {job.id[:8]}"), when=when)


def shown(digest) -> dict[str, list[str]]:
    return {s.key: [j.id for j in s.jobs] for s in digest.sections if s.jobs}


class TestTheWord:
    @pytest.mark.parametrize("text", [
        "notyet 1a2b3c4d", "not yet 1a2b3c4d", "Not Yet 1a2b3c4d",
        "not-yet 1a2b3c4d", "not_yet 1a2b3c4d",
    ])
    def test_every_spelling_means_not_yet(self, text):
        assert marks.parse(text) == [marks.Mark("not_yet", "1a2b3c4d")]

    def test_not_interested_still_means_skip(self):
        assert marks.parse("not interested 1a2b3c4d")[0].status == "not_interested"

    def test_the_phrase_is_matched_on_word_boundaries(self):
        # "cannot yet" contains "not yet" as a substring, not as words.
        assert marks.parse("cannot yet 1a2b3c4d") == []

    def test_the_link_round_trips(self, store):
        job = add(store)
        link = marks.mailto("bot@example.com", "notyet", [job])
        assert f"subject=notyet%20{job.id[:8]}" in link
        assert marks.parse(f"notyet {job.id[:8]}")[0].status == "not_yet"

    def test_he_sees_two_words_and_the_subject_carries_one(self):
        assert marks.label("notyet") == "not yet"
        assert marks.word_for("not_yet") == "not yet"
        assert marks.word_for("not_interested") == "skip"
        assert marks.word_for("shortlisted") == "later"


class TestTheDate:
    def test_a_mark_records_the_day_it_was_sent(self, store):
        job = add(store)
        mark(store, job)
        got = store.get(job.id)
        assert (got.status, got.status_date) == ("not_yet", MARKED)

    def test_the_pipeline_cannot_write_it(self):
        assert "status_date" in USER_COLUMNS
        assert "status_date" not in COMPUTED_COLUMNS

    def test_rereading_an_old_mark_does_not_move_the_date_back(self, store):
        """A replayed cache re-applies last year's message. The hold must
        still be timed from the newest thing he said."""
        job = add(store)
        mark(store, job, when=NEXT_YEAR)
        mark(store, job, when=MARKED)
        assert store.get(job.id).status_date == NEXT_YEAR

    def test_saying_it_again_next_year_restarts_the_hold(self, store):
        job = add(store)
        mark(store, job, when=MARKED)
        mark(store, job, when=NEXT_YEAR)
        assert store.get(job.id).status_date == NEXT_YEAR
        assert is_held(store.get(job.id), NEXT_YEAR)

    def test_an_existing_store_gains_the_column(self, tmp_path):
        """The NAS store predates the column; opening it must add it."""
        path = tmp_path / "old.db"
        s = Store(path)
        s.conn.execute("ALTER TABLE jobs DROP COLUMN status_date")
        s.conn.commit()
        s.close()
        s = Store(path)
        job = add(s)
        mark(s, job)
        assert s.get(job.id).status_date == MARKED
        s.close()


class TestTheHold:
    def test_held_for_the_year_it_was_said_in(self, store):
        job = add(store)
        mark(store, job)
        job = store.get(job.id)
        assert is_held(job, MARKED) and is_held(job, SAME_YEAR)
        assert not is_held(job, date(2027, 1, 1))
        assert is_back(job, date(2027, 1, 1))

    def test_skip_is_never_back(self, store):
        job = add(store)
        mark(store, job, "skip")
        job = store.get(job.id)
        assert not is_held(job, NEXT_YEAR) and not is_back(job, NEXT_YEAR)

    def test_it_leaves_the_digest_this_year(self, store, config):
        job = add(store, closing_date=MARKED + timedelta(days=3))
        mark(store, job)
        assert shown(build(store, config, today=MARKED + timedelta(days=1))) == {}

    def test_and_the_urgent_alert(self, store, config):
        job = add(store, closing_date=MARKED + timedelta(days=2))
        assert urgent_candidates(store.all_jobs(), config, today=MARKED)
        mark(store, job)
        assert urgent_candidates(store.all_jobs(), config, today=MARKED) == []


class TestComingBack:
    def _returned(self, store, **kw):
        """Marked in 2026; a source reports it again in 2027."""
        job = add(store, **kw)
        mark(store, job)
        store.conn.execute("UPDATE jobs SET last_seen = ? WHERE id = ?",
                           (NEXT_YEAR.isoformat(), job.id))
        store.conn.commit()
        return job

    def test_offered_again_next_year_in_its_own_section(self, store, config):
        job = self._returned(store)
        # He marked it from a digest, so the digest has shown it before. That
        # must not be what keeps it out.
        store.record_alert(job.id, MARKED, "digest")
        digest = build(store, config, today=NEXT_YEAR, since=NEXT_YEAR - timedelta(days=7))
        assert shown(digest) == {"back": [job.id]}
        text = render_text(digest)
        assert "OPEN AGAIN" in text and '[you said "not yet" in 2026]' in text
        assert "Open again" in render_html(digest)

    def test_offered_once_not_weekly(self, store, config):
        job = self._returned(store)
        digest = build(store, config, today=NEXT_YEAR)
        record_shown(store, digest)
        assert job.id in store.already_alerted("back-2027")
        assert back_kind(store.get(job.id), NEXT_YEAR) == "back-2027"
        later = build(store, config, today=NEXT_YEAR + timedelta(days=7))
        assert shown(later) == {}

    def test_but_its_deadline_still_gets_the_closing_section(self, store, config):
        job = self._returned(store, closing_date=NEXT_YEAR + timedelta(days=20))
        record_shown(store, build(store, config, today=NEXT_YEAR))
        near = NEXT_YEAR + timedelta(days=16)
        store.conn.execute("UPDATE jobs SET last_seen = ? WHERE id = ?",
                           (near.isoformat(), job.id))
        store.conn.commit()
        assert shown(build(store, config, today=near)) == {"closing": [job.id]}

    def test_not_offered_if_nothing_is_advertising_it(self, store, config):
        """The hold ending is not news. The listing being open is."""
        job = add(store, closing_date=MARKED + timedelta(days=5))
        mark(store, job)
        assert shown(build(store, config, today=NEXT_YEAR)) == {}

    def test_answering_not_yet_again_holds_it_for_that_year(self, store, config):
        job = self._returned(store)
        mark(store, job, when=NEXT_YEAR)
        assert shown(build(store, config, today=NEXT_YEAR + timedelta(days=1))) == {}


class TestNextYearsRoundLandsOnLastYearsRow:
    """Same employer, same title: dedupe matches the new ad to the old row.
    The row kept its first deadline for ever, so it stayed expired and the
    program could never be shown twice."""

    def _pair(self, stored_deadline, fresh_deadline):
        stored = Job(title="Engineering Vacation Program", company="KPMG",
                     company_norm="kpmg", title_norm="engineering vacation program",
                     location_bucket="sydney_metro", source_ids="prosple:2026",
                     closing_date=stored_deadline, first_seen=MARKED,
                     last_seen=MARKED, status="not_yet", status_date=MARKED)
        fresh = Job(title="Engineering Vacation Program", company="KPMG",
                    company_norm="kpmg", title_norm="engineering vacation program",
                    location_bucket="sydney_metro", source_ids="prosple:2027",
                    closing_date=fresh_deadline, first_seen=NEXT_YEAR,
                    last_seen=NEXT_YEAR)
        (merged,) = reconcile([fresh], [stored], threshold=0.85).to_update
        return merged

    def test_a_later_deadline_replaces_the_stored_one(self):
        merged = self._pair(date(2026, 10, 3), date(2027, 4, 1))
        assert merged.closing_date == date(2027, 4, 1)
        assert merged.last_seen == NEXT_YEAR
        # And what he said about it is untouched.
        assert (merged.status, merged.status_date) == ("not_yet", MARKED)

    def test_an_earlier_one_never_does(self):
        merged = self._pair(date(2027, 4, 1), date(2027, 3, 20))
        assert merged.closing_date == date(2027, 4, 1)

    def test_no_deadline_does_not_erase_one_in_the_same_round(self):
        # The stored deadline is still ahead when the fresh listing is seen.
        merged = self._pair(date(2027, 4, 1), None)
        assert merged.closing_date == date(2027, 4, 1)


class TestHeIsToldWhatHisMarksDid:
    """He reads the emails and nothing else, and a mark is sent to a mailbox
    nothing replies from."""

    def test_the_digest_counts_marks_since_the_last_one(self, store, config):
        for word in ("notyet", "notyet", "skip", "applied"):
            mark(store, add(store), word)
        mark(store, add(store), "skip", when=MARKED - timedelta(days=30))   # older
        digest = build(store, config, today=MARKED + timedelta(days=5),
                       since=MARKED - timedelta(days=2))
        assert digest.marked == {"not yet": 2, "skip": 1, "applied": 1}
        line = "marks received since the last digest: 1 applied · 2 not yet · 1 skip"
        assert line in render_text(digest)
        assert "1 applied · 2 not yet · 1 skip" in render_html(digest)
        assert digest.stats["not_yet"] == 2

    def test_a_mark_that_matched_nothing_is_reported(self, store, config):
        add(store)
        result = marks.apply(store, marks.parse("skip deadbeef"), when=MARKED)
        marks.note_unmatched(store, result.unmatched, MARKED)
        marks.note_unmatched(store, result.unmatched, MARKED)       # a re-read
        digest = build(store, config, today=MARKED + timedelta(days=5),
                       since=MARKED - timedelta(days=2))
        assert digest.unmatched_marks == ["skip deadbeef  (sent 28 Sep)"]
        assert not digest.is_empty
        assert "skip deadbeef" in render_text(digest)
        assert "skip deadbeef" in render_html(digest)

    def test_and_only_until_the_next_digest(self, store, config):
        result = marks.apply(store, marks.parse("skip deadbeef"), when=MARKED)
        marks.note_unmatched(store, result.unmatched, MARKED)
        digest = build(store, config, today=MARKED + timedelta(days=12),
                       since=MARKED + timedelta(days=5))
        assert digest.unmatched_marks == []

    def test_the_quoted_warning_cannot_mark_anything(self, store, config):
        """The warning prints "skip deadbeef" -- an action word and an id on
        one line. In a reply it is below the quote marker, so it is inert."""
        job = add(store)
        text = render_text(build(store, config, today=MARKED))
        quoted = "\n".join(f"> {line}" for line in text.splitlines())
        assert marks.parse(f"applied {job.id[:8]}\n\nOn Sat wrote:\n{quoted}") == [
            marks.Mark("applied", job.id[:8])
        ]
