"""Follow-up reminders (src/followup.py). The property that matters most is
WHEN: never before applications close, never absurdly late, once."""

from datetime import date, timedelta

import pytest

from src import followup, marks
from src.config import Config
from src.models import Job
from src.notify import DryRunMailer
from src.store import Store

APPLIED = date(2026, 10, 1)


@pytest.fixture
def config():
    return Config({"followup": dict(followup.DEFAULTS), "watchlist": {"employers": []}})


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "f.db")
    yield s
    s.close()


def job(**kw) -> Job:
    base = dict(title="Engineering Intern", company="Acme Robotics", company_norm="acme robotics",
                title_norm="engineering intern", source="seek", all_sources="seek",
                source_ids=f"seek:{id(kw)}", status="applied", applied_date=APPLIED,
                status_date=APPLIED, url="https://example.com/job")
    base.update(kw)
    return Job(**base)


def when(j, config):
    return followup.due_date(j, config)[0]


class TestTiming:
    def test_standard_is_two_weeks(self, config):
        assert when(job(), config) == APPLIED + timedelta(days=14)

    def test_casual_is_one_week(self, config):
        assert when(job(title="Casual Production Assembler"), config) == APPLIED + timedelta(days=7)
        seek_casual = job(title="Assembly Worker",
                          description="Casual and part-time listing from a SEEK saved search")
        assert followup.kind_of(seek_casual) == "casual"

    def test_a_program_is_three_weeks(self, config):
        assert when(job(title="2026/27 Summer Vacation Program"), config) == APPLIED + timedelta(days=21)
        assert followup.kind_of(job(title="Intern", source="prosple")) == "program"

    def test_never_before_applications_close(self, config):
        j = job(closing_date=date(2026, 10, 30))
        assert when(j, config) == date(2026, 11, 6)          # close + 7
        assert "applications closed" in followup.due_date(j, config)[2]

    def test_a_program_waits_two_weeks_past_its_close(self, config):
        j = job(title="Graduate Program 2027", closing_date=date(2026, 10, 30))
        assert when(j, config) == date(2026, 11, 13)

    def test_an_early_close_does_not_shorten_the_wait(self, config):
        j = job(closing_date=date(2026, 10, 3))              # close + 7 < applied + 14
        assert when(j, config) == APPLIED + timedelta(days=14)

    def test_a_close_before_applying_is_ignored(self, config):
        j = job(closing_date=date(2026, 9, 1))
        assert when(j, config) == APPLIED + timedelta(days=14)

    @pytest.mark.parametrize("status", ["new", "interviewing", "rejected", "not_interested",
                                        "shortlisted", "not_yet"])
    def test_only_applied_has_a_follow_up(self, config, status):
        assert followup.due_date(job(status=status), config) is None

    def test_a_reopened_position_has_no_follow_up(self, config):
        assert followup.due_date(job(round_started=date(2026, 10, 5)), config) is None


class TestCandidates:
    def test_due_today_is_in_overdue_within_limit_is_in(self, config):
        j = job()
        due = APPLIED + timedelta(days=14)
        assert followup.candidates([j], config, today=due)
        assert followup.candidates([j], config, today=due + timedelta(days=21))

    def test_not_yet_due_and_far_too_late_are_out(self, config):
        j = job()
        due = APPLIED + timedelta(days=14)
        assert not followup.candidates([j], config, today=due - timedelta(days=1))
        assert not followup.candidates([j], config, today=due + timedelta(days=22))

    def test_already_reminded_is_out(self, config):
        j = job(id="abc")
        assert not followup.candidates([j], config, today=date(2026, 10, 20), already={"abc"})


class TestContact:
    def test_a_recruiters_address_is_offered(self):
        j = job(description="Call Dave on 0491 570 156 | dave@recruiter.example")
        assert followup.contact(j) == "dave@recruiter.example"

    @pytest.mark.parametrize("address", [
        "WorkplaceAdjustment@aurecongroup.com", "noreply@company.com", "no-reply@x.com.au",
        "privacy@company.com", "accessibility@company.com", "jobs@seek.com.au",
    ])
    def test_the_wrong_doors_are_not(self, address):
        assert followup.contact(job(description=f"Contact {address} for help")) == ""

    def test_the_first_right_door_wins(self):
        j = job(description="Adjustments: WorkplaceAdjustment@a.com. Questions: careers@acme.com.au")
        assert followup.contact(j) == "careers@acme.com.au"


class TestEmail:
    def test_draft_names_the_role_and_the_date(self, config):
        due = followup.candidates([job()], config, today=date(2026, 10, 15))[0]
        subject, body = followup.draft(due, config)
        assert "Engineering Intern" in subject
        assert "Thursday 1 October" in body and "Acme Robotics" in body
        assert "[your name]" in body

    def test_profile_name_signs_it(self):
        cfg = Config({"followup": dict(followup.DEFAULTS), "profile": {"name": "Sam"}})
        due = followup.candidates([job()], cfg, today=date(2026, 10, 15))[0]
        assert followup.draft(due, cfg)[1].endswith("Sam")

    def test_message_carries_contact_link_and_outcome_marks(self, config):
        j = job(id="1234abcd" + "0" * 24, description="email jo@acme.com.au")
        dues = followup.candidates([j], config, today=date(2026, 10, 15))
        msg = followup.message(dues, date(2026, 10, 15), mark_to="bot@example.com", config=config)
        assert msg.subject == "[follow up] Acme Robotics — Engineering Intern"
        assert "mailto:jo@acme.com.au?subject=" in msg.html
        for action in ("interviewing", "rejected"):
            assert f"subject={action}%201234abcd" in msg.html
            assert f"{action} 1234abcd" in msg.text

    def test_no_contact_says_where_to_look(self, config):
        dues = followup.candidates([job()], config, today=date(2026, 10, 15))
        msg = followup.message(dues, date(2026, 10, 15), config=config)
        assert "confirmation email" in msg.text and "mailto:" not in msg.html

    def test_the_outcome_marks_are_ones_the_grammar_reads(self):
        assert marks.parse("interviewing 1234abcd")[0].status == "interviewing"
        assert marks.parse("rejected 1234abcd")[0].status == "rejected"


class TestSend:
    def _store_job(self, store, **kw):
        j = job(**kw)
        store.insert(j)
        store.conn.commit()
        return store.get(j.id)

    def test_sends_once(self, store, config):
        j = self._store_job(store)
        today = date(2026, 10, 15)
        mailer = DryRunMailer()
        mailer.dry_run = False      # a "real" send
        assert followup.send(store, [j], config, mailer, today=today)
        assert followup.send(store, [j], config, mailer, today=today) == []
        assert len(mailer.sent) == 1

    def test_a_dry_run_does_not_suppress_the_real_one(self, store, config):
        j = self._store_job(store)
        today = date(2026, 10, 15)
        assert followup.send(store, [j], config, DryRunMailer(), today=today)
        assert j.id not in store.already_alerted(followup.KIND)
        mailer = DryRunMailer()
        mailer.dry_run = False
        assert followup.send(store, [j], config, mailer, today=today)   # still fires

    def test_several_due_are_one_email(self, store, config):
        a = self._store_job(store, title="A Intern", source_ids="seek:a")
        b = self._store_job(store, title="B Intern", source_ids="seek:b")
        mailer = DryRunMailer()
        dues = followup.send(store, [a, b], config, mailer, today=date(2026, 10, 15))
        assert len(dues) == 2 and len(mailer.sent) == 1
        assert mailer.sent[0].subject == "[follow up] 2 applications to follow up on"

    def test_disabled(self, store, config):
        j = self._store_job(store)
        cfg = Config({"followup": {**followup.DEFAULTS, "enabled": False}})
        assert followup.send(store, [j], cfg, DryRunMailer(), today=date(2026, 10, 15)) == []

    def test_applying_again_to_a_new_round_gets_its_own_reminder(self, store, config):
        """`applied` answers a round. The first round's reminder used to be
        recorded against the listing, and silenced every later application."""
        j = self._store_job(store)
        mailer = DryRunMailer()
        mailer.dry_run = False
        assert followup.send(store, [j], config, mailer, today=date(2026, 10, 15))

        # The position opens again in March and he applies to that round.
        reopened = date(2027, 3, 1)
        store.conn.execute("UPDATE jobs SET round_started = ? WHERE id = ?",
                           (reopened.isoformat(), j.id))
        again = store.get(j.id)
        assert followup.send(store, [again], config, mailer,
                             today=date(2027, 3, 20)) == []     # not applied yet
        store.set_user_columns(j.id, status="applied", applied_date=date(2027, 3, 5),
                               when=date(2027, 3, 5))
        store.conn.commit()
        again = store.get(j.id)

        assert followup.send(store, [again], config, mailer, today=date(2027, 3, 20))
        assert followup.send(store, [again], config, mailer,
                             today=date(2027, 3, 21)) == []     # and only once
        assert len(mailer.sent) == 2
