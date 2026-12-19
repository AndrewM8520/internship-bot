"""The run report printed by run_ingest.py.

Nothing reads this output back, so it is easy to break without noticing.
These pin the parts that carry a judgement rather than just a number.
"""

from src import report
from src.ingest.details import DetailStats
from src.ingest.gmail import MailFetchStats, SourceStats
from src.models import Job


def _state(job):
    return (job.eligibility_verdict, job.role_level, job.relevance,
            job.relocation_support)


class TestMailSummary:
    def test_labels_print_in_name_order_with_their_counts(self, capsys):
        stats = MailFetchStats(run_id="20261219T000000Z", per_source={
            "seek": SourceStats(folder="Jobs/Seek", messages_seen=4, listings=30,
                                uid_range="10-13"),
            "indeed": SourceStats(folder="Jobs/Indeed", messages_seen=2, listings=0,
                                  empty_messages=2, uid_range="5-6"),
        })
        report.print_mail_summary(stats)
        lines = capsys.readouterr().out.splitlines()
        rows = [line for line in lines if line.startswith("  Jobs/")]
        assert [row.split()[0] for row in rows] == ["Jobs/Indeed", "Jobs/Seek"]
        assert rows[0].split()[1:] == ["2", "0", "2", "5-6"]
        assert rows[1].split()[1:] == ["4", "30", "0", "10-13"]

    def test_a_source_error_is_printed_under_its_row(self, capsys):
        stats = MailFetchStats(per_source={
            "seek": SourceStats(folder="Jobs/Seek", error="login refused"),
        })
        report.print_mail_summary(stats)
        assert "    ! login refused" in capsys.readouterr().out


class TestDetailsSummary:
    def test_only_the_gates_that_changed_are_named(self, capsys):
        job = Job(title="Engineering Intern", company="Arup",
                  eligibility_verdict="open", role_level="student",
                  relevance="relevant", relocation_support="unclear")
        before = {job.id: ("unknown", "student", "unclear", "unclear")}
        stats = DetailStats(candidates=1, read=1, fetched=1, changed=[job])
        report.print_details_summary(stats, before, _state)
        out = capsys.readouterr().out
        assert "Arup — Engineering Intern: year unknown -> open, relevance unclear -> relevant" in out
        assert "level" not in out.split("Engineering Intern:")[1]

    def test_a_row_nothing_changed_about_is_not_listed(self, capsys):
        job = Job(title="Engineering Intern", company="Arup")
        stats = DetailStats(candidates=1, read=1, fetched=1, changed=[job])
        report.print_details_summary(stats, {job.id: _state(job)}, _state)
        assert "Engineering Intern" not in capsys.readouterr().out


class TestEligibilityDiagnostics:
    def test_snippets_are_blamed_when_descriptions_were_cut_short(self, capsys):
        report.print_eligibility_diagnostics([Job(description_is_complete=False)])
        out = capsys.readouterr().out
        assert "1/1 descriptions were snippets rather than full text" in out
        assert "Every description was complete" not in out

    def test_full_text_that_states_no_year_is_not_blamed_on_data(self, capsys):
        report.print_eligibility_diagnostics([Job(description_is_complete=True)])
        out = capsys.readouterr().out
        assert ("  Every description was complete, so this is not a data problem: these\n"
                "  listings genuinely state no year level. `unknown` is the honest answer.") in out
        assert "snippets" not in out
