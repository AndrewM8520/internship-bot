"""Digest composition and the urgent alert.

Nothing here sends: DryRunMailer is the transport throughout, which is also
what --dry-run uses. A send is a different Mailer, not a skipped branch.
"""

from datetime import date, timedelta

import pytest

from src.config import Config
from src.digest import (
    as_message,
    build,
    build_fresh,
    send_fresh,
    record_shown,
    render_html,
    render_text,
    row_verdict_label,
    send_urgent,
    urgent_candidates,
)
from src.models import Job
from src.notify import DryRunMailer
from src.store import Store

TODAY = date(2026, 8, 12)


@pytest.fixture
def config():
    return Config({
        "digest": {"closing_within_days": 7, "urgent_enabled": True,
                   "caps": {"closing": 15, "open": 10, "soft": 10,
                            "unknown": 10, "shortlisted": 15,
                            "urgent_per_run": 5}},
        "scoring": {"closing_urgency": {"urgent_days": 5}},
    })


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "digest.db")
    yield s
    s.close()


def add(store, **kw) -> Job:
    base = dict(
        title="Engineering Intern", company="Arup", company_norm="arup",
        title_norm="engineering intern", location="Sydney",
        location_bucket="sydney_metro", source="adzuna", all_sources="adzuna",
        source_ids=f"adzuna:{kw.get('source_ids', id(kw))}", norm_version=1,
        first_seen=TODAY, last_seen=TODAY, score=50.0,
        eligibility_verdict="unknown", url="https://example.com/job",
        # An `open` in these tests is one the listing SAID (src/digest.py:
        # inferred_open is the other kind, tested in test_november_review).
        eligibility_confidence="medium",
        # Default to a student role: these tests are about SECTIONS, not
        # about the role-level gate, which has its own class below.
        role_level="student", role_level_evidence='title: "intern"',
        # Likewise for relevance: these tests are about sections, not gates.
        relevance="relevant", relevance_evidence='title: "engineering"',
    )
    base.update(kw)
    job = Job(**base)
    store.insert(job)
    store.conn.commit()
    return job


class TestSections:
    def test_new_listings_come_before_the_ones_about_to_close(self, store, config):
        """DECIDED 2026-11-13. It was deadlines first; my marks showed that
        a listing days from closing is one I skip, and usually filled."""
        add(store, title="New this week", score=30.0, eligibility_verdict="open")
        add(store, title="Closing in two days", score=99.0,
            closing_date=TODAY + timedelta(days=2), company="Cochlear",
            company_norm="cochlear")

        digest = build(store, config, today=TODAY, since=None)
        shown = [s.key for s in digest.sections if s.jobs]
        assert shown == ["open", "closing"]
        closing = next(s for s in digest.sections if s.key == "closing")
        assert [j.title for j in closing.jobs] == ["Closing in two days"]
        text = render_text(digest)
        assert text.index("New this week") < text.index("Closing in two days")

    def test_a_job_shown_as_closing_is_not_repeated_below(self, store, config):
        add(store, title="Closing", closing_date=TODAY + timedelta(days=3),
            eligibility_verdict="open")
        digest = build(store, config, today=TODAY, since=None)
        assert [s.key for s in digest.sections if s.jobs] == ["closing"]
        assert len(digest.rendered_ids) == 1

    def test_filed_for_2028_never_appears(self, store, config):
        """penultimate_only / graduates_only live in the sheet only."""
        for verdict in ("penultimate_only", "graduates_only", "final_year"):
            add(store, title=f"a {verdict} role", eligibility_verdict=verdict,
                score=99.0, closing_date=TODAY + timedelta(days=1))
        digest = build(store, config, today=TODAY, since=None)
        assert digest.is_empty
        assert digest.stats["filed_year"] == 3
        assert digest.stats["filed_other"] == 0

    def test_applied_jobs_drop_out(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=2), status="applied")
        digest = build(store, config, today=TODAY, since=None)
        assert digest.is_empty

    def test_shortlisted_but_unapplied_is_the_nag_list(self, store, config):
        add(store, title="Nag me", status="shortlisted")
        digest = build(store, config, today=TODAY, since=None)
        nag = next(s for s in digest.sections if s.key == "shortlisted")
        assert [j.title for j in nag.jobs] == ["Nag me"]

    def test_unknown_gets_its_own_section(self, store, config):
        """On real data `open` is ~1% and `unknown` is 90%. A digest built
        only from PLAN s9's sections would arrive empty every week."""
        add(store, title="No year stated", eligibility_verdict="unknown")
        digest = build(store, config, today=TODAY, since=None)
        section = next(s for s in digest.sections if s.key == "unknown")
        assert [j.title for j in section.jobs] == ["No year stated"]

    def test_sections_are_capped_and_report_the_remainder(self, store, config):
        for i in range(25):
            add(store, title=f"Role {i}", score=float(i), source_ids=f"x{i}")
        digest = build(store, config, today=TODAY, since=None)
        section = next(s for s in digest.sections if s.key == "unknown")
        assert len(section.jobs) == 10
        assert section.total == 25
        assert section.hidden == 15
        assert section.jobs[0].score == 24.0     # ranked, not arbitrary


class TestNewness:
    def test_only_listings_first_seen_since_the_last_digest_are_new(
        self, store, config
    ):
        add(store, title="Old", first_seen=TODAY - timedelta(days=10))
        add(store, title="Fresh", first_seen=TODAY, source_ids="fresh")
        digest = build(store, config, today=TODAY, since=TODAY - timedelta(days=7))
        section = next(s for s in digest.sections if s.key == "unknown")
        assert [j.title for j in section.jobs] == ["Fresh"]

    def test_the_first_ever_digest_covers_everything(self, store, config):
        add(store, title="Old", first_seen=TODAY - timedelta(days=90))
        digest = build(store, config, today=TODAY, since=None)
        section = next(s for s in digest.sections if s.key == "unknown")
        assert len(section.jobs) == 1

    def test_the_watermark_round_trips(self, store):
        assert store.get_last_digest() is None
        store.set_last_digest(TODAY)
        assert store.get_last_digest() == TODAY


class TestRendering:
    def test_text_and_html_both_render(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=1), score=63.4)
        digest = build(store, config, today=TODAY, since=None)
        text, markup = render_text(digest), render_html(digest)
        for output in (text, markup):
            assert "Engineering Intern" in output
            assert "Arup" in output
        assert "closes in 1d" in text

    def test_html_has_no_images_or_external_assets(self, store, config):
        add(store)
        markup = render_html(build(store, config, today=TODAY, since=None))
        assert "<img" not in markup
        assert "<script" not in markup
        assert "<link" not in markup

    def test_a_title_with_html_in_it_is_escaped(self, store, config):
        add(store, title="Intern <script>alert(1)</script>")
        markup = render_html(build(store, config, today=TODAY, since=None))
        assert "<script>alert(1)</script>" not in markup
        assert "&lt;script&gt;" in markup

    def test_closing_today_is_stated_plainly(self, store, config):
        add(store, closing_date=TODAY)
        digest = build(store, config, today=TODAY, since=None)
        assert "CLOSES TODAY" in render_text(digest)

    def test_subject_leads_with_what_is_new(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=2))
        add(store, title="Another", source_ids="adzuna:2")
        digest = build(store, config, today=TODAY, since=None)
        assert digest.subject == "[internships] 2 new · 1 closing soon"

    def test_each_row_says_how_long_it_has_been_up(self, store, config):
        add(store, title="Fresh", first_seen=TODAY - timedelta(days=2))
        add(store, title="Old news", source_ids="adzuna:2",
            first_seen=TODAY - timedelta(days=40), last_seen=TODAY)
        digest = build(store, config, today=TODAY, since=TODAY - timedelta(days=60))
        text = render_text(digest)
        assert "listed 2d ago" in text
        assert "listed 40d ago" not in text          # silent once it is not news
        assert "listed 2d ago" in render_html(digest)

    def test_message_carries_both_parts(self, store, config):
        add(store)
        message = as_message(build(store, config, today=TODAY, since=None))
        email = message.as_email("bot@example.com", "me@example.com")
        assert email.get_content_type() == "multipart/alternative"
        assert email["To"] == "me@example.com"


class TestYearLevelLabel:
    """Issue #3: "year level not stated" was on every internship row of the
    12 December digest. A row never repeats its section's heading, and in
    the sections that mix verdicts the not-stated label is short."""

    def test_not_stated_rows_say_nothing_under_their_own_heading(self, store, config):
        add(store)
        digest = build(store, config, today=TODAY, since=None)
        assert [s.key for s in digest.sections if s.jobs] == ["unknown"]
        text, markup = render_text(digest), render_html(digest)
        assert "NEW, YEAR LEVEL NOT STATED" in text
        for output in (text, markup):
            assert "year not stated" not in output
            assert output.lower().count("year level not stated") == 1   # the heading

    def test_open_rows_do_not_repeat_their_heading_either(self, store, config):
        add(store, eligibility_verdict="open")
        digest = build(store, config, today=TODAY, since=None)
        assert "open to your year level" not in render_text(digest)   # heading is upper-case
        assert render_html(digest).count("open to your year level") == 1

    def test_a_mixed_section_labels_each_row(self, store, config):
        soon = TODAY + timedelta(days=2)
        add(store, title="Silent", closing_date=soon)
        add(store, title="Said so", source_ids="adzuna:2", closing_date=soon,
            eligibility_verdict="open")
        digest = build(store, config, today=TODAY, since=None)
        assert [s.key for s in digest.sections if s.jobs] == ["closing"]
        for output in (render_text(digest), render_html(digest)):
            assert "year not stated" in output
            assert "open to your year level" in output
            assert "year level not stated" not in output

    def test_an_empty_label_leaves_no_stray_separator(self, store, config):
        add(store, first_seen=TODAY - timedelta(days=2))     # "listed 2d ago" only
        markup = render_html(build(store, config, today=TODAY, since=None))
        assert "listed 2d ago" in markup
        assert 'font-size:13px"> · ' not in markup

    def test_the_rule(self):
        unknown = Job(eligibility_verdict="unknown")
        said = Job(eligibility_verdict="open", eligibility_confidence="high")
        read = Job(eligibility_verdict="open", eligibility_confidence="low")
        assert row_verdict_label(unknown, "unknown") == ""
        assert row_verdict_label(unknown, "closing") == "year not stated"
        assert row_verdict_label(said, "open") == ""
        assert row_verdict_label(read, "open") != ""         # shown apart, but not here
        assert row_verdict_label(read, "read") == ""
        assert row_verdict_label(said, "read") == "open to your year level"


class TestScoreWhy:
    """Issue #4: "score 56" alone means nothing; each row says why."""

    def test_each_row_says_why_in_both_emails(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=2))     # a Friday
        digest = build(store, config, today=TODAY, since=None)
        assert "closes Fri" in next(iter(digest.why.values()))
        assert "why: " in render_text(digest) and "closes Fri" in render_text(digest)
        assert "score 50: " in render_html(digest)

    def test_the_new_listings_email_says_why_too(self, store, config):
        add(store, first_seen=TODAY)
        digest = build_fresh(store, config, today=TODAY)
        assert digest.why and "why: Sydney" in render_text(digest)


def _contrast_on_white(hex_colour: str) -> float:
    """WCAG 2 contrast ratio of a colour against white."""
    h = hex_colour.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    def channel(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(int(h[i:i + 2], 16)) for i in (0, 2, 4))
    return 1.05 / (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05)


class TestColours:
    """Issue #6: the emails are recoloured by each client's dark mode, so
    every colour has to be one that survives that. The first condition is
    that it reads in light mode at all."""

    def test_every_text_colour_reads_on_white(self, store, config):
        import re
        add(store, title="Closing", closing_date=TODAY + timedelta(days=2))
        add(store, title="Open", source_ids="adzuna:2", eligibility_verdict="open")
        for i in range(3):                    # a group: its "all 3 roles" label
            add(store, title=f"Role {i}", company="WSP", company_norm="wsp",
                source_ids=f"adzuna:g{i}", closing_date=TODAY + timedelta(days=3))
        digest = build(store, config, today=TODAY, since=None)
        digest.mark_to = "bot-inbox@gmail.com"
        digest.unmatched_marks = ["applied 1234abcd"]
        # The "seen before" tag, whose grey is picked inside an f-string.
        digest.seen_before = frozenset(j.id for s in digest.sections for j in s.jobs)
        markup = render_html(digest)
        # Text colours only; `color:#fff` sits on the dark section bar.
        colours = set(re.findall(r'(?<![-\w])color:\s*(#[0-9a-fA-F]{3,6})', markup)) - {"#fff"}
        assert colours
        weak = {c: round(_contrast_on_white(c), 2) for c in colours
                if _contrast_on_white(c) < 4.5}
        assert weak == {}

    def test_the_section_bar_is_not_near_black(self, store, config):
        # Gmail on Android leaves dark parts alone and darkens the page
        # around them, and a #1a1a1a bar vanished into it.
        add(store)
        markup = render_html(build(store, config, today=TODAY, since=None))
        assert "background:#3c4043" in markup and "background:#1a1a1a" not in markup


class TestUrgent:
    def test_fires_only_inside_the_window(self, store, config):
        soon = add(store, title="2 days", closing_date=TODAY + timedelta(days=2))
        add(store, title="20 days", closing_date=TODAY + timedelta(days=20),
            source_ids="far")
        add(store, title="no date", source_ids="none")

        found = urgent_candidates(store.all_jobs(), config, today=TODAY)
        assert [j.id for j in found] == [soon.id]

    def test_an_expired_listing_does_not_fire(self, store, config):
        add(store, closing_date=TODAY - timedelta(days=1))
        assert urgent_candidates(store.all_jobs(), config, today=TODAY) == []

    def test_never_fires_twice_for_the_same_job(self, store, config):
        """Re-firing every two days until the deadline passes is how an
        urgent alert becomes something you filter out."""
        job = add(store, closing_date=TODAY + timedelta(days=2))
        mailer = DryRunMailer(dry_run=False)      # behaves like a real send

        first = send_urgent(store, store.all_jobs(), config, mailer, today=TODAY)
        assert [j.id for a in first for j in a.jobs] == [job.id]

        second = send_urgent(store, store.all_jobs(), config, mailer, today=TODAY)
        assert second == []
        assert len(mailer.sent) == 1

    def test_filed_for_2028_never_fires(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=1),
            eligibility_verdict="graduates_only")
        assert urgent_candidates(store.all_jobs(), config, today=TODAY) == []

    def test_an_applied_job_never_fires(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=1), status="applied")
        assert urgent_candidates(store.all_jobs(), config, today=TODAY) == []

    def test_the_subject_carries_the_point(self, store, config):
        add(store, company="Cochlear", closing_date=TODAY + timedelta(days=2))
        mailer = DryRunMailer()
        send_urgent(store, store.all_jobs(), config, mailer, today=TODAY)
        assert mailer.sent[0].subject == "[URGENT] Cochlear — closes in 2d (Fri 14 Aug)"

    def test_the_body_is_three_lines(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=1))
        mailer = DryRunMailer()
        send_urgent(store, store.all_jobs(), config, mailer, today=TODAY)
        assert len(mailer.sent[0].text.strip().split("\n")) == 3

    def test_a_run_cannot_send_a_flood(self, store, config):
        """Twelve DIFFERENT employers is twelve real decisions, so the cap
        still bites."""
        for i in range(12):
            add(store, title=f"Role {i}", company=f"Employer {i}",
                company_norm=f"employer {i}", source_ids=f"u{i}",
                closing_date=TODAY + timedelta(days=1))
        mailer = DryRunMailer()
        sent = send_urgent(store, store.all_jobs(), config, mailer, today=TODAY)
        assert len(sent) == 5


class TestUrgentGrouping:
    """One employer advertising a program as N discipline-specific listings
    is one decision, not N. WSP posts twelve, AECOM six.
    """

    def _send(self, store, config, mailer=None):
        mailer = mailer or DryRunMailer()
        sent = send_urgent(store, store.all_jobs(), config, mailer, today=TODAY)
        return sent, mailer

    def _wsp(self, store, n=12, **kw):
        for i in range(n):
            add(store, title=f"Summer Internship - Discipline {i}",
                company="WSP Australia", company_norm="wsp australia",
                source_ids=f"wsp{i}", score=50.0 - i,
                closing_date=TODAY + timedelta(days=2), **kw)

    def test_one_employer_one_deadline_is_one_email(self, store, config):
        self._wsp(store)
        sent, mailer = self._send(store, config)
        assert len(sent) == 1
        assert len(mailer.sent) == 1
        assert len(sent[0].jobs) == 12

    def test_the_subject_says_how_many(self, store, config):
        self._wsp(store)
        _sent, mailer = self._send(store, config)
        assert mailer.sent[0].subject == (
            "[URGENT] WSP Australia — 12 roles — closes in 2d (Fri 14 Aug)"
        )

    def test_every_role_is_in_the_body(self, store, config):
        self._wsp(store, n=3)
        _sent, mailer = self._send(store, config)
        body = mailer.sent[0].text
        for i in range(3):
            assert f"Summer Internship - Discipline {i}" in body

    def test_roles_are_listed_best_first(self, store, config):
        self._wsp(store, n=3)
        _sent, mailer = self._send(store, config)
        body = mailer.sent[0].text
        positions = [body.index(f"Discipline {i}") for i in range(3)]
        assert positions == sorted(positions), "score 50, 49, 48 -> that order"

    def test_grouping_does_not_cost_the_cap_its_reach(self, store, config):
        """Before grouping, a cap of 5 against WSP's twelve meant every other
        employer's deadline was silently starved."""
        self._wsp(store)
        add(store, title="Vacation Program", company="Cochlear",
            company_norm="cochlear", source_ids="coch",
            closing_date=TODAY + timedelta(days=2))
        sent, _ = self._send(store, config)
        assert {a.company for a in sent} == {"WSP Australia", "Cochlear"}

    def test_a_different_deadline_is_a_different_alert(self, store, config):
        """Same employer, two programs closing on different days -- two
        decisions, and one is more urgent than the other."""
        self._wsp(store, n=2)
        add(store, title="Graduate Program", company="WSP Australia",
            company_norm="wsp australia", source_ids="wsp-grad",
            closing_date=TODAY + timedelta(days=4))
        sent, _ = self._send(store, config)
        assert len(sent) == 2
        assert [a.closing_date for a in sent] == [
            TODAY + timedelta(days=2), TODAY + timedelta(days=4)
        ]

    def test_every_job_in_a_group_is_recorded_not_just_the_first(self, store, config):
        """Otherwise the eleven that shared the email each re-alert on their
        own next run -- reintroducing the flood one run later."""
        self._wsp(store)
        mailer = DryRunMailer(dry_run=False)      # behaves like a real send
        self._send(store, config, mailer)

        assert len(store.already_alerted("urgent")) == 12
        assert send_urgent(store, store.all_jobs(), config, mailer, today=TODAY) == []

    def test_blank_company_names_do_not_merge_into_one_alert(self, store, config):
        """company_norm is the key, so rows without one must key on
        themselves rather than collecting in a single nameless bucket."""
        for i in range(3):
            add(store, title=f"Role {i}", company="", company_norm="",
                source_ids=f"anon{i}", closing_date=TODAY + timedelta(days=1))
        sent, _ = self._send(store, config)
        assert len(sent) == 3

    def test_it_can_be_turned_off(self, store):
        config = Config({"digest": {"urgent_enabled": False}})
        add(store, closing_date=TODAY + timedelta(days=1))
        mailer = DryRunMailer()
        assert send_urgent(store, store.all_jobs(), config, mailer, today=TODAY) == []


class TestUrgentCoversTheWholeStore:
    def test_a_listing_becomes_urgent_as_time_passes_not_only_when_found(
        self, store, config
    ):
        """PLAN s9 says "a newly-found listing ... closes within 5 days", but
        a listing crosses into the window purely because time passed. Scanning
        only the current run's results would never look at it again.
        """
        old = add(store, first_seen=TODAY - timedelta(days=21),
                  closing_date=TODAY + timedelta(days=3))
        mailer = DryRunMailer()
        sent = send_urgent(store, store.all_jobs(), config, mailer, today=TODAY)
        assert [j.id for a in sent for j in a.jobs] == [old.id]

    def test_it_fires_on_the_day_it_enters_the_window(self, store, config):
        job = add(store, closing_date=TODAY + timedelta(days=10))
        mailer = DryRunMailer()
        assert send_urgent(store, store.all_jobs(), config, mailer,
                           today=TODAY) == []

        six_days_later = TODAY + timedelta(days=6)      # now 4 days out
        sent = send_urgent(store, store.all_jobs(), config, mailer,
                           today=six_days_later)
        assert [j.id for a in sent for j in a.jobs] == [job.id]


class TestDryRunDoesNotSuppress:
    """A preview that suppresses the thing it previews is worse than none.

    Regression: the first version recorded every alert regardless of
    transport, so one --dry-run-email marked four real deadlines as
    already-notified and the genuine send that followed found nothing to do.
    """

    def test_a_dry_run_does_not_record_the_alert(self, store, config):
        add(store, closing_date=TODAY + timedelta(days=1))
        send_urgent(store, store.all_jobs(), config, DryRunMailer(), today=TODAY)
        assert store.already_alerted("urgent") == set()

    def test_a_real_send_after_a_dry_run_still_fires(self, store, config):
        job = add(store, closing_date=TODAY + timedelta(days=1))

        send_urgent(store, store.all_jobs(), config, DryRunMailer(), today=TODAY)

        real = DryRunMailer(dry_run=False)
        sent = send_urgent(store, store.all_jobs(), config, real, today=TODAY)

        assert [j.id for a in sent for j in a.jobs] == [job.id]
        assert store.already_alerted("urgent") == {job.id}

    def test_the_real_mailer_is_not_marked_dry(self):
        from src.notify import Mailer
        assert Mailer.dry_run is False
        assert DryRunMailer().dry_run is True


class TestRoleLevelGate:
    """The second gate. Eligibility asks what YEAR a listing wants; this asks
    whether it is a student role at all.

    Reported from the sheet: pages of "Senior Anthropologist", "Software
    Engineer", "Maintenance Fitter" -- full-time roles that never mention a
    year level, so eligibility correctly returned `unknown` and they were
    surfaced anyway.
    """

    @pytest.mark.parametrize("level", ["professional", "graduate", "unclear"])
    def test_non_student_roles_never_reach_the_digest(self, store, config, level):
        add(store, title="Senior Anthropologist", role_level=level,
            closing_date=TODAY + timedelta(days=1), score=90.0)
        digest = build(store, config, today=TODAY, since=None)
        assert digest.is_empty

    @pytest.mark.parametrize("level", ["student", "entry"])
    def test_student_and_entry_roles_do(self, store, config, level):
        add(store, title="Workshop Assistant", role_level=level)
        digest = build(store, config, today=TODAY, since=None)
        assert not digest.is_empty

    def test_a_filtered_role_is_kept_in_the_store(self, store, config):
        """Filed away, never deleted -- same treatment as the 2028 rows."""
        job = add(store, title="Senior Engineer", role_level="professional")
        build(store, config, today=TODAY, since=None)
        assert store.get(job.id) is not None

    def test_urgent_alerts_use_the_same_gate(self, store, config):
        """A senior role closing tomorrow must not interrupt the reader."""
        add(store, title="Senior Engineer", role_level="professional",
            closing_date=TODAY + timedelta(days=1))
        assert urgent_candidates(store.all_jobs(), config, today=TODAY) == []

    def test_both_gates_are_required(self, store, config):
        add(store, title="Graduate Program", role_level="student",
            eligibility_verdict="graduates_only")
        add(store, title="Senior Intern?", role_level="professional",
            eligibility_verdict="open", source_ids="two")
        assert build(store, config, today=TODAY, since=None).is_empty


class TestRelevanceGate:
    """The third gate. Reported from the sheet after the role gate landed:
    Chef de Cuisine, oncology research fellows, a JPMorgan finance
    traineeship. Real student roles, wrong field entirely.
    """

    @pytest.mark.parametrize("level", ["off_topic", "unclear"])
    def test_off_field_roles_never_reach_the_digest(self, store, config, level):
        add(store, title="Chef de Cuisine", relevance=level, score=90.0,
            closing_date=TODAY + timedelta(days=1))
        assert build(store, config, today=TODAY, since=None).is_empty

    @pytest.mark.parametrize("level", ["relevant", "watchlist"])
    def test_in_field_roles_do(self, store, config, level):
        add(store, title="Mechatronics Intern", relevance=level)
        assert not build(store, config, today=TODAY, since=None).is_empty

    def test_a_watchlist_employer_passes_without_a_discipline_word(self, store, config):
        """'Internship (Grid Solutions)' at Siemens Energy names no discipline
        at all — the field is implied by the employer."""
        add(store, title="Internship (Grid Solutions)", company="Siemens Energy",
            relevance="watchlist")
        assert not build(store, config, today=TODAY, since=None).is_empty

    def test_all_three_gates_are_required(self, store, config):
        add(store, title="Chef Intern", relevance="off_topic")
        add(store, title="Senior Mech Engineer", role_level="professional",
            source_ids="b")
        add(store, title="Graduate Program", eligibility_verdict="graduates_only",
            source_ids="c")
        assert build(store, config, today=TODAY, since=None).is_empty

    def test_urgent_alerts_use_the_same_gate(self, store, config):
        add(store, title="Chef de Cuisine", relevance="off_topic",
            closing_date=TODAY + timedelta(days=1))
        assert urgent_candidates(store.all_jobs(), config, today=TODAY) == []


class TestTheWatermarkRecordsWhatWasSent:
    """`set_last_digest` closes the "new since" window, so an unsent digest
    must not move it. It used to: a quiet week still closed the window, and a
    listing that became surfaced later -- a backfill, a lexicon change, a gate
    it now passes -- carried a `first_seen` older than the watermark and was
    never "new" to any future digest.
    """

    @pytest.fixture
    def run(self, monkeypatch, tmp_path):
        import run_digest

        sent = []

        class FakeMailer:
            to = "someone@example.com"

            def __init__(self, config):
                pass

            def send(self, message):
                sent.append(message)

        monkeypatch.setattr(run_digest, "Mailer", FakeMailer)
        monkeypatch.setattr(run_digest, "load_config", lambda: Config({
            "digest": {"closing_within_days": 7, "send_when_empty": False,
                       "caps": {"closing": 15, "open": 10, "soft": 10,
                                "unknown": 10, "shortlisted": 15}},
        }))
        db = tmp_path / "digest-run.db"

        def go(*argv):
            return run_digest.main([*argv, "--db", str(db)]), sent

        go.db = db
        return go

    def test_an_empty_digest_leaves_the_window_open(self, run):
        code, sent = run()
        assert code == 0
        assert sent == [], "nothing to report, so nothing was sent"
        store = Store(run.db)
        assert store.get_last_digest() is None
        store.close()

    def test_a_sent_digest_records_it(self, run):
        store = Store(run.db)
        add(store, first_seen=date.today(), last_seen=date.today())
        store.close()

        code, sent = run()
        assert code == 0 and len(sent) == 1
        store = Store(run.db)
        assert store.get_last_digest() == date.today()
        store.close()

    def test_no_watermark_still_wins_over_a_send(self, run):
        store = Store(run.db)
        add(store, first_seen=date.today(), last_seen=date.today())
        store.close()

        code, sent = run("--no-watermark")
        assert code == 0 and len(sent) == 1
        store = Store(run.db)
        assert store.get_last_digest() is None
        store.close()

    def test_a_dry_run_never_records(self, run):
        store = Store(run.db)
        add(store, first_seen=date.today(), last_seen=date.today())
        store.close()

        code, sent = run("--dry-run")
        assert code == 0 and sent == []
        store = Store(run.db)
        assert store.get_last_digest() is None
        store.close()


class TestStaleData:
    """A failed ingest is otherwise visible only in journalctl. If ingest has
    been failing for three weeks on an expired app password, Saturday's digest
    still sends happily from the stale store and "0 new" is the only tell."""

    def _config(self, days=5):
        return Config({
            "digest": {"closing_within_days": 7, "stale_after_days": days,
                       "caps": {"closing": 15, "open": 10, "soft": 10,
                                "unknown": 10, "shortlisted": 15}},
        })

    def test_fresh_data_says_nothing(self, store):
        add(store, last_seen=TODAY)
        digest = build(store, self._config(), today=TODAY, since=None)
        assert digest.stale_days is None
        assert "stale" not in render_text(digest)

    def test_an_ingest_that_stopped_running_is_named_in_the_digest(self, store):
        add(store, last_seen=TODAY - timedelta(days=21))
        digest = build(store, self._config(), today=TODAY, since=None)
        assert digest.stale_days == 21
        text = render_text(digest)
        assert "21 days" in text and "stale data" in text
        assert "journalctl --user -u internship-ingest -n 40" in text
        assert "21 days" in render_html(digest)

    def test_on_the_nas_it_points_at_the_log_file_not_the_journal(
            self, store, monkeypatch):
        """deploy/container-run.sh sets INTERNSHIP_LOG_DIR. There is no
        journalctl in the container, and I read the digest on a phone: the
        command it prints has to be one that works where the bot runs."""
        from src.config import PROJECT_ROOT
        monkeypatch.setenv("INTERNSHIP_LOG_DIR", str(PROJECT_ROOT / "data" / "logs"))
        add(store, last_seen=TODAY - timedelta(days=21))
        digest = build(store, self._config(), today=TODAY, since=None)
        for rendered in (render_text(digest), render_html(digest)):
            assert "tail -n 40 data/logs/internship-ingest.log" in rendered
            assert "journalctl" not in rendered

    def test_a_log_dir_outside_the_checkout_is_printed_in_full(self, monkeypatch):
        from src.digest import how_to_look
        monkeypatch.setenv("INTERNSHIP_LOG_DIR", "/var/log/internship")
        assert how_to_look(60).startswith(
            "tail -n 60 /var/log/internship/internship-ingest.log")

    def test_the_threshold_is_configurable_and_can_be_switched_off(self, store):
        add(store, last_seen=TODAY - timedelta(days=6))
        assert build(store, self._config(), today=TODAY, since=None).stale_days == 6
        assert build(store, self._config(days=30), today=TODAY,
                     since=None).stale_days is None
        assert build(store, self._config(days=0), today=TODAY,
                     since=None).stale_days is None

    def test_an_empty_store_is_not_reported_as_stale(self, store):
        """Nothing ingested yet is a first run, not a broken one."""
        assert build(store, self._config(), today=TODAY, since=None).stale_days is None



class TestOnlyLiveListingsAreShown:
    """Measured 2026-09-19: 34 of the 50 best-scoring surfaced rows were
    already closed, and the "new" sections did not check."""

    def test_a_new_listing_whose_deadline_has_passed_is_left_out(self, store, config):
        add(store, title="Closed", closing_date=TODAY - timedelta(days=1),
            eligibility_verdict="open")
        add(store, title="Open", eligibility_verdict="open", source_ids="o")
        digest = build(store, config, today=TODAY, since=None)
        section = next(s for s in digest.sections if s.key == "open")
        assert [j.title for j in section.jobs] == ["Open"]
        assert digest.stats["hidden"] == 1

    def test_an_undated_listing_nothing_has_seen_in_weeks_is_left_out(
        self, store, config
    ):
        add(store, title="Vanished", first_seen=TODAY - timedelta(days=80),
            last_seen=TODAY - timedelta(days=60))
        add(store, title="Dated", first_seen=TODAY - timedelta(days=80),
            last_seen=TODAY - timedelta(days=60), source_ids="d",
            closing_date=TODAY + timedelta(days=30))
        digest = build(store, config, today=TODAY, since=None)
        titles = [j.title for s in digest.sections for j in s.jobs]
        assert titles == ["Dated"]          # a stated future deadline is proof

    def test_an_expired_listing_never_fires_an_urgent_alert(self, store, config):
        add(store, closing_date=TODAY - timedelta(days=1))
        assert urgent_candidates(store.all_jobs(), config, today=TODAY) == []

    def test_a_shortlisted_row_stays_on_the_nag_list_briefly_after_closing(
        self, store, config
    ):
        add(store, title="Just closed", status="shortlisted",
            closing_date=TODAY - timedelta(days=3))
        add(store, title="Long closed", status="shortlisted", source_ids="l",
            closing_date=TODAY - timedelta(days=40))
        digest = build(store, config, today=TODAY, since=None)
        nag = next(s for s in digest.sections if s.key == "shortlisted")
        assert [j.title for j in nag.jobs] == ["Just closed"]
        assert "closed 3d ago" in render_text(digest)

    def test_the_footer_counts_one_population(self, store, config):
        add(store, title="Live", closing_date=TODAY + timedelta(days=20))
        add(store, title="Dead", closing_date=TODAY - timedelta(days=20),
            source_ids="dead")
        add(store, title="Senior", role_level="professional", source_ids="s")
        stats = build(store, config, today=TODAY, since=None).stats
        assert stats["surfaced"] == 1
        assert stats["with_deadline"] == 1      # was 2: the dead one counted
        assert stats["hidden"] == 1
        assert (stats["filed_year"], stats["filed_other"]) == (0, 1)
        assert stats["stored"] == 3


class TestWhatHeHasAlreadyBeenShown:
    """I read only the emails and never mark the sheet, so "seen" has to
    come from what the digests themselves showed."""

    def test_a_listing_ingested_after_that_days_digest_is_new_next_week(
        self, store, config
    ):
        """Strict `first_seen > since` lost it forever: on a catch-up boot the
        digest can run before the ingest, and then first_seen == since."""
        last_digest = TODAY - timedelta(days=7)
        add(store, title="Same day", first_seen=last_digest)
        digest = build(store, config, today=TODAY, since=last_digest)
        section = next(s for s in digest.sections if s.key == "unknown")
        assert [j.title for j in section.jobs] == ["Same day"]

    def test_a_listing_already_shown_is_not_new_again(self, store, config):
        last_digest = TODAY - timedelta(days=7)
        job = add(store, title="Shown last week", first_seen=last_digest)
        store.record_alert(job.id, last_digest, "digest")
        digest = build(store, config, today=TODAY, since=last_digest)
        assert digest.is_empty

    def test_live_listings_never_shown_get_their_own_section(self, store, config):
        since = TODAY - timedelta(days=7)
        shown = add(store, title="Shown", first_seen=TODAY - timedelta(days=20))
        store.record_alert(shown.id, since, "digest")
        add(store, title="Missed", first_seen=TODAY - timedelta(days=20),
            source_ids="m")
        digest = build(store, config, today=TODAY, since=since)
        earlier = next(s for s in digest.sections if s.key == "earlier")
        assert [j.title for j in earlier.jobs] == ["Missed"]

    def test_record_shown_then_nothing_repeats(self, store, config):
        since = TODAY - timedelta(days=7)
        add(store, title="Fresh")
        add(store, title="Backlog", first_seen=TODAY - timedelta(days=20),
            source_ids="b")
        first = build(store, config, today=TODAY, since=since)
        assert record_shown(store, first) == 2
        again = build(store, config, today=TODAY, since=since)
        assert again.is_empty

    def test_building_a_digest_records_nothing(self, store, config):
        """A dry run must not mark listings as seen that I never saw."""
        add(store, title="Fresh")
        build(store, config, today=TODAY, since=None)
        assert store.already_alerted("digest") == set()

    def test_the_closing_section_says_which_deadlines_are_repeats(
        self, store, config
    ):
        seen = add(store, title="Old deadline", company="Cochlear",
                   company_norm="cochlear", closing_date=TODAY + timedelta(days=2))
        store.record_alert(seen.id, TODAY - timedelta(days=7), "digest")
        add(store, title="New deadline", source_ids="n",
            closing_date=TODAY + timedelta(days=3))
        text = render_text(build(store, config, today=TODAY, since=None))
        assert "Old deadline  [seen before]" in text
        assert "New deadline  [NEW]" in text


class TestOneProgramIsOneEntry:
    """WSP advertises one summer program as a dozen listings, one per
    discipline. On 2026-09-19 they held ten consecutive places in the ranking."""

    def _wsp(self, store, n, **kw):
        return [
            add(store, title=f"Summer Internship - Discipline {i}", company="WSP",
                company_norm="wsp", source_ids=f"w{i}", score=50.0 + i,
                closing_date=TODAY + timedelta(days=20), **kw)
            for i in range(n)
        ]

    def test_siblings_sharing_a_deadline_render_as_one_entry(self, store, config):
        self._wsp(store, 5)
        add(store, title="Something else", company="Cochlear",
            company_norm="cochlear", source_ids="c", score=10.0)
        digest = build(store, config, today=TODAY, since=None)
        section = next(s for s in digest.sections if s.key == "unknown")
        assert len(section.entries) == 2
        group = section.entries[0]
        assert len(group.jobs) == 5
        assert group.lead.title == "Summer Internship - Discipline 4"   # best first
        assert section.total == 6 and section.hidden == 0
        text = render_text(digest)
        assert "WSP — 5 roles, one deadline" in text
        assert text.count("- Summer Internship - Discipline") == 5      # every link kept
        assert "5 roles, one deadline" in render_html(digest)

    def test_the_cap_counts_entries_so_one_employer_cannot_fill_a_section(
        self, store
    ):
        tight = Config({"digest": {"caps": {"unknown": 2}}})
        self._wsp(store, 6)
        add(store, title="Other A", company="A", company_norm="a", source_ids="a",
            score=5.0)
        add(store, title="Other B", company="B", company_norm="b", source_ids="b",
            score=4.0)
        section = next(s for s in build(store, tight, today=TODAY, since=None).sections
                       if s.key == "unknown")
        assert [e.lead.company for e in section.entries] == ["WSP", "A"]
        assert section.hidden == 1

    def test_two_roles_are_not_a_program(self, store, config):
        self._wsp(store, 2)
        section = next(s for s in build(store, config, today=TODAY, since=None).sections
                       if s.key == "unknown")
        assert len(section.entries) == 2

    def test_undated_listings_are_never_grouped(self, store, config):
        """Without a shared deadline, one employer's roles are just roles --
        grouping on the name alone folds a recruiter's whole book into a line."""
        for i in range(4):
            add(store, title=f"Role {i}", company="Recruiter",
                company_norm="recruiter", source_ids=f"r{i}")
        section = next(s for s in build(store, config, today=TODAY, since=None).sections
                       if s.key == "unknown")
        assert len(section.entries) == 4


class TestNewListingsEmail:
    """The email each ingest sends between digests (2026-11-13): what went up
    this week and has not been shown, so a Monday listing does not wait for
    Saturday."""

    MONDAY = date(2026, 11, 16)

    def _add(self, store, **kw):
        kw.setdefault("last_seen", kw.get("first_seen", self.MONDAY))
        return add(store, **kw)

    def _real_mailer(self):
        mailer = DryRunMailer()
        mailer.dry_run = False
        return mailer

    def test_it_shows_what_is_new_best_first(self, store, config):
        self._add(store, title="Found today", score=40.0, first_seen=self.MONDAY)
        self._add(store, title="Found Friday, better", score=60.0, source_ids="adzuna:2",
            first_seen=self.MONDAY - timedelta(days=3))
        digest = build_fresh(store, config, today=self.MONDAY)
        assert [j.title for j in digest.sections[0].jobs] == [
            "Found Friday, better", "Found today"]
        assert digest.subject == "[internships] 2 new listings"
        text = render_text(digest)
        assert text.startswith("new listings — Mon 16 Nov 2026")
        assert "listed today" in text and "worth looking at" not in text
        assert "Saturday" in render_html(digest)

    def test_old_listings_are_not_announced_as_new(self, store, config):
        """A backlog row, or one a rule change has just surfaced, is the
        digest's business. So is an alert re-sent for a month-old listing:
        its posted date is today, its first sight is not."""
        self._add(store, title="Backlog", first_seen=self.MONDAY - timedelta(days=30),
            last_seen=self.MONDAY)
        self._add(store, title="Re-alerted", source_ids="adzuna:2",
            first_seen=self.MONDAY - timedelta(days=30), posted_date=self.MONDAY,
            last_seen=self.MONDAY)
        assert build_fresh(store, config, today=self.MONDAY).rendered_ids == []
        assert send_fresh(store, config, self._real_mailer(), today=self.MONDAY) is None

    def test_answered_and_filed_listings_stay_out(self, store, config):
        self._add(store, title="Skipped", status="not_interested", first_seen=self.MONDAY)
        self._add(store, title="Senior", source_ids="adzuna:2", role_level="professional",
            first_seen=self.MONDAY)
        self._add(store, title="Closed", source_ids="adzuna:3", first_seen=self.MONDAY,
            closing_date=self.MONDAY - timedelta(days=1))
        assert build_fresh(store, config, today=self.MONDAY).rendered_ids == []

    def test_each_listing_is_sent_once_and_the_digest_carries_on(self, store, config):
        job = self._add(store, title="Found today", first_seen=self.MONDAY)
        mailer = self._real_mailer()
        assert send_fresh(store, config, mailer, today=self.MONDAY) is not None
        assert send_fresh(store, config, mailer,
                          today=self.MONDAY + timedelta(days=2)) is None
        assert len(mailer.sent) == 1
        saturday = build(store, config, today=self.MONDAY + timedelta(days=5),
                         since=self.MONDAY - timedelta(days=2))
        assert job.id not in saturday.rendered_ids

    def test_a_dry_run_does_not_use_up_the_listing(self, store, config):
        self._add(store, title="Found today", first_seen=self.MONDAY)
        assert send_fresh(store, config, DryRunMailer(), today=self.MONDAY) is not None
        assert send_fresh(store, config, self._real_mailer(), today=self.MONDAY) is not None

    def test_not_on_the_digests_own_day(self, store, config):
        saturday = self.MONDAY + timedelta(days=5)
        self._add(store, title="Found today", first_seen=saturday)
        assert send_fresh(store, config, self._real_mailer(), today=saturday) is None

    def test_the_cap_counts_entries_and_says_what_is_left(self, store, config):
        for n in range(13):
            self._add(store, title=f"Role {n}", source_ids=f"adzuna:{n}", company=f"Co {n}",
                company_norm=f"co {n}", first_seen=self.MONDAY)
        digest = build_fresh(store, config, today=self.MONDAY)
        assert len(digest.rendered_ids) == 10
        assert digest.subject == "[internships] 10 new listings (+3 more on Saturday)"


def test_the_sheet_link_is_left_out_while_the_sync_is_off(monkeypatch):
    """I turned the sheet off on 2026-11-17; a link to it under this week's
    listings would offer a copy that stopped that day."""
    from src.config import Config
    from src.digest import _sheet_url

    monkeypatch.setenv("SHEET_ID", "abc123")
    assert _sheet_url(Config({"sheets": {"enabled": False}})) == ""
    assert _sheet_url(Config({})) == ""
    assert _sheet_url(Config({"sheets": {"enabled": True}})).endswith("/d/abc123/edit")
