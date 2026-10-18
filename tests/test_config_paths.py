"""Every config path the code reads must resolve in the real config.yaml.

`Config.get` returns its default for a missing path without complaint, which
is right at runtime and is also how `scoring.source_values` and
`scoring.closing_urgency` sat one indent level out, under the wrong parent,
from the day they were written until 2026-09-19. Nothing failed: every source
scored the 0.4 fallback, and the urgency windows fell back to code defaults
that happened to equal the configured ones -- so retuning them in config.yaml
would have silently done nothing.

This records every path read while the real components are constructed and
exercised, and fails on any miss that is not deliberately optional.
"""

from datetime import date

import pytest

from src.config import Config, load_config

#: Paths the code may read that config.yaml is ALLOWED not to define. Adding
#: to this set is a decision: it says "the code default is the intended value".
OPTIONAL = {
    "digest.smtp_host", "digest.smtp_port",     # src/notify.py defaults
    "relevance.exclude",                        # replaces the module default
    "relevance.title_veto",
    "relevance.other_disciplines",              # replace the module defaults
    "relevance.civil_employers",
    "profile.name",                             # draft sign-off; placeholder when unset
    "role_level.patterns",                      # extends the module default
    "role_level.description_patterns",
}


class Recording(Config):
    def __init__(self, data):
        super().__init__(data)
        self.missed: set[str] = set()
        self.read: set[str] = set()

    def get(self, path, default=None):
        sentinel = object()
        value = super().get(path, sentinel)
        self.read.add(path)
        if value is sentinel:
            self.missed.add(path)
            return default
        return value


@pytest.fixture
def recording():
    return Recording(load_config().raw)


def _exercise(config, tmp_path):
    from src.digest import build, urgent_candidates
    from src.eligibility import EligibilityClassifier
    from src.models import Job
    from src.relevance import RelevanceClassifier
    from src.relocation import RelocationClassifier
    from src.rolelevel import RoleLevelClassifier
    from src.score import Scorer
    from src.sheet import TopView
    from src.store import Store
    from src.watchlist import employers

    today = date(2026, 9, 19)
    EligibilityClassifier(config)
    RoleLevelClassifier(config)
    RelevanceClassifier(config)
    RelocationClassifier(config)
    employers(config)
    job = Job(title="Engineering Intern", company="Arup", company_norm="arup",
              source="adzuna", first_seen=today, last_seen=today)
    Scorer(config, today=today).score(job)
    store = Store(tmp_path / "paths.db")
    try:
        build(store, config, today=today, since=None)
        urgent_candidates([job], config, today=today)
        TopView(None, store, config, dry_run=True, today=today).rows()
    finally:
        store.close()


def test_every_path_the_code_reads_exists_in_config_yaml(recording, tmp_path):
    _exercise(recording, tmp_path)
    unexpected = recording.missed - OPTIONAL
    assert not unexpected, (
        f"read by the code but absent from config.yaml: {sorted(unexpected)}. "
        f"Either the key is mis-nested in config.yaml, or it is genuinely "
        f"optional and belongs in OPTIONAL."
    )


def test_the_blocks_that_were_misnested_now_resolve(recording, tmp_path):
    _exercise(recording, tmp_path)
    for path in ("scoring.source_values", "scoring.closing_urgency.urgent_days",
                 "scoring.closing_urgency.boost_days"):
        assert path in recording.read, f"{path} is no longer read; update this test"
        assert path not in recording.missed


def test_source_values_actually_reach_the_scorer():
    from src.score import Scorer

    scorer = Scorer(load_config())
    assert scorer.source_values.get("prosple") == 1.0
    assert scorer.source_values.get("adzuna") == 0.4


def test_no_source_value_names_a_source_that_does_not_exist():
    """`macquarie: 1.00` scored a source nothing has ever produced."""
    from src.parsers import known_sources

    real = set(known_sources()) | {"adzuna", "watchlist"}
    configured = set(load_config().get("scoring.source_values", {}))
    assert configured <= real, configured - real
