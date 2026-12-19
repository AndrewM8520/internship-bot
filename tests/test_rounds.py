"""`applied` answers a ROUND, not a listing.

He applied, did not get it, and the employer opens the same position again
-- same employer, same title, so it lands on the row he marked. He wants to
hear about that, whether it is six weeks or a year later, and he does not
want to be reminded of the round he has already applied to.
"""

from datetime import date, timedelta

import pytest

from src import marks
from src.config import Config
from src.dedupe import reconcile, starts_new_round
from src.digest import (
    build, record_shown, render_html, render_text, send_urgent, urgent_kind,
)
from src.models import Job
from src.store import COMPUTED_COLUMNS, Store
from src.surfacing import in_new_round, is_answered, is_back

APPLIED = date(2026, 9, 26)
DEADLINE = date(2026, 9, 30)
REOPENED = date(2027, 2, 14)


def job(**kw) -> Job:
    base = dict(
        title="Production Operators", company="HUBER+SUHNER",
        company_norm="huber suhner", title_norm="production operators",
        location="Sydney", location_bucket="sydney_metro", source="macquarie",
        all_sources="macquarie", source_ids="macquarie:1", norm_version=1,
        first_seen=APPLIED, last_seen=APPLIED, score=60.0,
        eligibility_verdict="unknown", url="https://example.com/job",
        role_level="entry", relevance="relevant",
    )
    base.update(kw)
    return Job(**base)


def fresh(seen, **kw) -> Job:
    return job(source_ids=f"macquarie:{seen.isoformat()}", first_seen=seen,
               last_seen=seen, **kw)


class TestWhatCountsAsANewRound:
    GAP = 21

    def new(self, stored, incoming):
        return starts_new_round(stored, incoming, self.GAP)

    def test_a_deadline_ahead_after_one_that_passed(self):
        assert self.new(job(closing_date=DEADLINE),
                        fresh(REOPENED, closing_date=date(2027, 3, 1)))

    def test_six_weeks_later_is_enough(self):
        seen = DEADLINE + timedelta(days=42)
        assert self.new(job(closing_date=DEADLINE),
                        fresh(seen, closing_date=seen + timedelta(days=14)))

    def test_ten_silent_days_is_enough_when_the_dates_agree(self):
        stored = job(closing_date=DEADLINE, last_seen=DEADLINE)
        for days, expected in ((9, False), (10, True)):
            seen = DEADLINE + timedelta(days=days)
            assert self.new(stored, fresh(
                seen, closing_date=seen + timedelta(days=14))) is expected

    def test_a_rolling_deadline_on_a_running_ad_is_not_a_round(self):
        """EY's vacationer program, from the store: deadline 17 Aug, still
        advertised every week, and on 26 Sep the listing said 16 Oct. He has
        applied; nothing reopened."""
        stored = job(closing_date=date(2026, 8, 17), last_seen=date(2026, 9, 23))
        incoming = fresh(date(2026, 9, 26), closing_date=date(2026, 10, 16))
        assert not self.new(stored, incoming)
        (merged,) = reconcile([incoming], [stored], threshold=0.85).to_update
        assert merged.round_started is None
        assert merged.closing_date == date(2026, 10, 16)     # but it IS live

    def test_an_extension_is_not_a_new_round(self):
        # Seen while the stored deadline is still ahead; the date moved out.
        assert not self.new(job(closing_date=DEADLINE),
                            fresh(date(2026, 9, 28), closing_date=date(2026, 10, 14)))

    def test_a_stale_alert_repeating_the_old_deadline_is_not(self):
        assert not self.new(job(closing_date=DEADLINE),
                            fresh(date(2026, 10, 5), closing_date=DEADLINE))

    def test_no_deadlines_silence_then_a_sighting(self):
        assert self.new(job(), fresh(APPLIED + timedelta(days=21)))
        assert not self.new(job(), fresh(APPLIED + timedelta(days=20)))

    def test_a_weekly_alert_never_builds_up_a_gap(self):
        stored = job()
        for week in range(1, 9):
            seen = APPLIED + timedelta(days=7 * week)
            (stored,) = reconcile([fresh(seen)], [stored], threshold=0.85).to_update
            assert stored.round_started is None
            assert stored.last_seen == seen

    def test_closed_round_then_a_source_that_states_no_deadline(self):
        stored = job(closing_date=DEADLINE, last_seen=DEADLINE)
        assert not self.new(stored, fresh(DEADLINE + timedelta(days=5)))
        assert self.new(stored, fresh(REOPENED))

    def test_the_silence_signal_can_be_switched_off(self):
        assert not starts_new_round(job(), fresh(REOPENED), 0)
        dated = (job(closing_date=DEADLINE),
                 fresh(REOPENED, closing_date=date(2027, 3, 1)))
        assert starts_new_round(*dated, 0)            # the dated signal still works
        assert not starts_new_round(*dated, 21, 0)    # and has its own switch

    def test_a_replayed_old_cache_is_not_a_round(self):
        stored = job(last_seen=REOPENED)
        assert not self.new(stored, fresh(APPLIED))


class TestTheBotsOwnDowntimeIsNotSilence:
    """Silence is measured while the bot was looking. Replayed on a store
    last run 16 Nov, a 19 Dec ingest turned 148 listings into new rounds --
    they had not gone quiet, the NAS had."""

    LAST_RUN = date(2026, 11, 16)
    BACK = date(2026, 12, 19)

    def test_a_listing_seen_on_the_last_run_before_an_outage_is_the_same_round(self):
        stored = job(first_seen=date(2026, 9, 1), last_seen=self.LAST_RUN)
        assert not starts_new_round(stored, fresh(self.BACK), 21,
                                    previous_run=self.LAST_RUN)

    def test_without_run_history_the_old_rule_stands(self):
        stored = job(first_seen=date(2026, 9, 1), last_seen=self.LAST_RUN)
        assert starts_new_round(stored, fresh(self.BACK), 21)

    def test_real_silence_before_the_outage_still_counts(self):
        """Gone for 25 days while the bot ran, then the bot was off: still a
        listing that came down and went back up."""
        stored = job(first_seen=date(2026, 9, 1), last_seen=date(2026, 10, 22))
        assert starts_new_round(stored, fresh(self.BACK), 21,
                                previous_run=self.LAST_RUN)

    def test_the_normal_cadence_changes_nothing(self):
        """A run two days before this one is no outage: the full gap counts."""
        stored = job(last_seen=APPLIED)
        seen = APPLIED + timedelta(days=21)
        assert starts_new_round(stored, fresh(seen), 21,
                                previous_run=seen - timedelta(days=2))

    def test_reconcile_reads_the_previous_run_from_the_run_dates(self):
        stored = job(first_seen=date(2026, 9, 1), last_seen=self.LAST_RUN)
        runs = [date(2026, 11, 14), self.LAST_RUN, self.BACK]
        (merged,) = reconcile([fresh(self.BACK)], [stored], threshold=0.85,
                              run_dates=runs).to_update
        assert merged.round_started is None


class TestTheMerge:
    def merge(self, stored, incoming):
        (merged,) = reconcile([incoming], [stored], threshold=0.85).to_update
        return merged

    def test_the_row_takes_the_new_rounds_facts_and_keeps_what_he_said(self):
        stored = job(closing_date=DEADLINE, status="applied",
                     applied_date=APPLIED, status_date=APPLIED)
        merged = self.merge(stored, fresh(REOPENED, closing_date=date(2027, 3, 1)))
        assert merged.id == stored.id
        assert merged.round_started == REOPENED
        assert merged.closing_date == date(2027, 3, 1)
        assert (merged.status, merged.applied_date, merged.status_date) == (
            "applied", APPLIED, APPLIED)

    def test_a_new_round_with_no_deadline_does_not_inherit_the_old_one(self):
        """Or the row is expired the moment it comes back."""
        merged = self.merge(job(closing_date=DEADLINE, last_seen=DEADLINE),
                            fresh(REOPENED))
        assert merged.round_started == REOPENED and merged.closing_date is None

    def test_a_third_round_moves_it_again(self):
        stored = job(closing_date=DEADLINE)
        stored = self.merge(stored, fresh(REOPENED, closing_date=date(2027, 3, 1)))
        third = date(2027, 9, 1)
        stored = self.merge(stored, fresh(third, closing_date=date(2027, 9, 20)))
        assert stored.round_started == third

    def test_the_pipeline_owns_the_column(self):
        assert "round_started" in COMPUTED_COLUMNS


class TestWhatHeSaidIsAboutTheRound:
    def test_applied_answers_the_round_it_was_said_in(self):
        mine = job(status="applied", status_date=APPLIED, applied_date=APPLIED)
        assert is_answered(mine, APPLIED) and not is_back(mine, APPLIED)
        mine.round_started = REOPENED
        assert in_new_round(mine)
        assert not is_answered(mine, REOPENED) and is_back(mine, REOPENED)

    def test_applying_to_the_new_round_answers_it(self):
        mine = job(status="applied", status_date=REOPENED + timedelta(days=2),
                   round_started=REOPENED)
        assert is_answered(mine, REOPENED + timedelta(days=3))

    def test_marked_the_day_it_reopened_counts_as_this_round(self):
        mine = job(status="applied", status_date=REOPENED, round_started=REOPENED)
        assert is_answered(mine, REOPENED)

    @pytest.mark.parametrize("status", ["rejected", "interviewing"])
    def test_rejected_and_interviewing_are_about_a_round_too(self, status):
        mine = job(status=status, status_date=APPLIED, round_started=REOPENED)
        assert is_back(mine, REOPENED)

    def test_skip_is_for_good(self):
        mine = job(status="not_interested", status_date=APPLIED,
                   round_started=REOPENED)
        assert is_answered(mine, REOPENED) and not is_back(mine, REOPENED)

    def test_a_mark_from_before_status_date_existed(self):
        """The NAS store holds an `applied` written by the old code: an
        applied_date and no status_date."""
        mine = job(status="applied", applied_date=APPLIED, round_started=REOPENED)
        assert is_back(mine, REOPENED)
        assert is_answered(job(status="applied", applied_date=APPLIED), REOPENED)


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "rounds.db")
    yield s
    s.close()


@pytest.fixture
def config():
    return Config({"digest": {"closing_within_days": 7, "group_min": 3,
                              "hide_after_days_unseen": 45, "urgent_enabled": True},
                   "scoring": {"closing_urgency": {"urgent_days": 5}}})


def shown(digest) -> dict[str, list[str]]:
    return {s.key: [j.id for j in s.jobs] for s in digest.sections if s.jobs}


class Outbox:
    dry_run = False

    def __init__(self):
        self.sent = []

    def send(self, message):
        self.sent.append(message)


class TestEndToEnd:
    def _applied_then_reopened(self, store, new_deadline):
        mine = job(closing_date=DEADLINE)
        store.insert(mine)
        store.record_alert(mine.id, APPLIED, "digest")      # he saw it...
        store.record_alert(mine.id, APPLIED, "urgent")      # ...and was alerted
        marks.apply(store, marks.parse(f"applied {mine.id[:8]}"), when=APPLIED)
        store.conn.commit()
        result = reconcile([fresh(REOPENED, closing_date=new_deadline)],
                           store.all_jobs(), threshold=0.85)
        store.upsert_many(result.to_update, {j.id for j in store.all_jobs()})
        store.conn.commit()
        return store.get(mine.id)

    def test_no_reminder_for_the_round_he_applied_to(self, store, config):
        mine = job(closing_date=DEADLINE)
        store.insert(mine)
        marks.apply(store, marks.parse(f"applied {mine.id[:8]}"), when=APPLIED)
        assert shown(build(store, config, today=APPLIED + timedelta(days=1))) == {}
        assert send_urgent(store, store.all_jobs(), config, Outbox(),
                           today=DEADLINE - timedelta(days=1)) == []

    def test_offered_again_when_it_reopens_and_only_once(self, store, config):
        mine = self._applied_then_reopened(store, REOPENED + timedelta(days=30))
        assert mine.round_started == REOPENED and mine.status == "applied"

        digest = build(store, config, today=REOPENED)
        assert shown(digest) == {"back": [mine.id]}
        assert "[you applied 26 Sep 2026]" in render_text(digest)
        assert "you applied 26 Sep 2026" in render_html(digest)

        record_shown(store, digest)
        assert shown(build(store, config, today=REOPENED + timedelta(days=7))) == {}

    def test_the_new_deadline_gets_its_own_urgent_alert(self, store, config):
        mine = self._applied_then_reopened(store, REOPENED + timedelta(days=3))
        assert urgent_kind(mine) == f"urgent-{REOPENED.isoformat()}"
        outbox = Outbox()
        sent = send_urgent(store, store.all_jobs(), config, outbox, today=REOPENED)
        assert [a.jobs[0].id for a in sent] == [mine.id]
        # And not a second time for the same round.
        assert send_urgent(store, store.all_jobs(), config, outbox,
                           today=REOPENED + timedelta(days=1)) == []

    def test_closing_section_says_why_it_is_back(self, store, config):
        mine = self._applied_then_reopened(store, REOPENED + timedelta(days=3))
        digest = build(store, config, today=REOPENED)
        assert shown(digest) == {"closing": [mine.id]}
        assert "open again — you applied 26 Sep 2026" in render_text(digest)

    def test_applying_again_quietens_it_and_moves_the_date(self, store, config):
        mine = self._applied_then_reopened(store, REOPENED + timedelta(days=30))
        again = REOPENED + timedelta(days=4)
        marks.apply(store, marks.parse(f"applied {mine.id[:8]}"), when=again)
        got = store.get(mine.id)
        assert (got.applied_date, got.status_date) == (again, again)
        assert shown(build(store, config, today=again + timedelta(days=1))) == {}

    def test_a_third_round_is_offered_too(self, store, config):
        mine = self._applied_then_reopened(store, REOPENED + timedelta(days=30))
        record_shown(store, build(store, config, today=REOPENED))
        third = date(2027, 9, 1)
        result = reconcile([fresh(third, closing_date=third + timedelta(days=30))],
                           store.all_jobs(), threshold=0.85)
        store.upsert_many(result.to_update, {j.id for j in store.all_jobs()})
        store.conn.commit()
        assert shown(build(store, config, today=third)) == {"back": [mine.id]}
