from datetime import date
from pathlib import Path

import pytest
import yaml

from src.config import load_config
from src.eligibility import EligibilityClassifier

CORPUS = Path(__file__).parent / "fixtures" / "eligibility" / "corpus.yaml"
TODAY = date(2026, 8, 11)

#: Verdicts the user actually acts on. Losing one of these is the expensive
#: failure; a false positive here only costs 30 seconds of reading.
SURFACED = {"open", "soft_penultimate"}


@pytest.fixture(scope="module")
def clf():
    return EligibilityClassifier(load_config(), today=TODAY)


@pytest.fixture(scope="module")
def cases():
    return yaml.safe_load(CORPUS.read_text(encoding="utf-8"))["cases"]


def _classify(clf, case):
    return clf.classify(
        case["text"], text_is_complete=case["complete"], title=case.get("title", "")
    )


def test_corpus_is_big_enough_and_covers_every_verdict(cases):
    assert len(cases) >= 40, "corpus too small to mean anything"
    covered = {c["expected"] for c in cases}
    assert covered == {
        "open", "soft_penultimate", "penultimate_only",
        "final_year", "graduates_only", "unknown",
    }


@pytest.mark.parametrize("case", yaml.safe_load(CORPUS.read_text(encoding="utf-8"))["cases"],
                         ids=lambda c: c["id"])
def test_each_case(clf, case):
    got = _classify(clf, case)
    assert got.verdict == case["expected"], (
        f"\n  case:     {case['id']}"
        f"\n  text:     {case['text'][:120]}"
        f"\n  expected: {case['expected']}"
        f"\n  got:      {got.verdict} ({got.confidence}) -- {got.reason}"
        f"\n  evidence: {got.evidence}"
    )


def test_recall_on_surfaced_verdicts_is_perfect(clf, cases):
    """The gate. A listing the user is eligible for must never be filed into a
    class that docs/plan.md s9 excludes from the digest.
    """
    missed = []
    for case in cases:
        if case["expected"] not in SURFACED:
            continue
        got = _classify(clf, case)
        if got.verdict not in SURFACED:
            missed.append((case["id"], case["expected"], got.verdict, got.evidence))

    assert not missed, "eligible listings were filed out of reach:\n" + "\n".join(
        f"  {i}: expected {e}, got {g} -- {ev}" for i, e, g, ev in missed
    )


def test_precision_is_reported_not_asserted(clf, cases, capsys):
    predicted = [c for c in cases if _classify(clf, c).verdict in SURFACED]
    correct = [c for c in predicted if c["expected"] in SURFACED]
    precision = len(correct) / len(predicted) if predicted else 0.0
    with capsys.disabled():
        print(f"\n  surfaced precision: {precision:.0%} "
              f"({len(correct)}/{len(predicted)}) -- reported, not gated")
    assert precision > 0.5, "so many false positives the digest would be useless"


def test_open_from_an_incomplete_description_requires_an_explicit_signal(clf, cases):
    """Absence of year language in a snippet must never become `open`.

    This is the failure mode that looks like success: a wall of confident
    `eligible` that actually means "we did not read the listing".
    """
    for case in cases:
        if case["complete"]:
            continue
        got = _classify(clf, case)
        if got.verdict == "open":
            assert got.evidence, (
                f"{case['id']}: `open` on a snippet with no supporting evidence"
            )
            assert "no year requirement" not in got.reason


def test_snippet_matches_never_reach_high_confidence(clf):
    got = clf.classify(
        "Open to penultimate year students only.",
        text_is_complete=False,
        title="Vacation Program",
    )
    assert got.verdict == "penultimate_only"
    assert got.confidence == "medium"


def test_complete_text_with_a_direct_match_reaches_high_confidence(clf):
    got = clf.classify(
        "Open to penultimate year students only.",
        text_is_complete=True,
        title="Vacation Program",
    )
    assert got.confidence == "high"


def test_absence_inference_is_always_low_confidence(clf):
    got = clf.classify(
        "Casual CAD work for a small consultancy. Flexible hours.",
        text_is_complete=True,
        title="Junior Drafter",
    )
    assert got.verdict == "open"
    assert got.confidence == "low"


def test_evidence_is_always_populated_for_a_signal_driven_verdict(clf, cases):
    for case in cases:
        got = _classify(clf, case)
        if got.verdict != "unknown" and "no year requirement" not in got.reason:
            assert got.evidence, f"{case['id']}: verdict with no auditable evidence"


def test_graduation_year_is_read_from_config_not_hardcoded():
    from src.config import Config

    early = EligibilityClassifier(
        Config({**load_config().raw, "profile": {"graduation_year": 2027,
                                                 "penultimate_year": 2026}}),
        today=TODAY,
    )
    text = "We are seeking students graduating in 2027 or 2028."
    # Same sentence, different profile -> different verdict.
    assert early.classify(text, text_is_complete=True, title="Intern").verdict == "open"
    late = EligibilityClassifier(load_config(), today=TODAY)
    assert late.classify(text, text_is_complete=True, title="Intern").verdict == (
        "penultimate_only"
    )


@pytest.mark.parametrize("text", [
    "Open to students graduating from 2027 onwards.",
    "For students graduating 2027 onwards.",
    "Applications welcome from those graduating in or after 2027.",
    "Open to students graduating 2027 and onwards.",
])
def test_open_ended_later_does_not_require_the_word_or(clf, text):
    """The marker required "or", so "from 2027 onwards" expanded to exactly
    {2027} and a 2029 graduate was filed graduates_only at HIGH confidence --
    an eligible listing hidden from the digest, confidently."""
    result = clf.classify(text, text_is_complete=True, title="Engineering Intern")
    assert result.verdict == "open", result.evidence


def test_a_single_stated_year_is_still_that_year_only(clf):
    """The expansion must not swallow the ordinary case: "graduating in 2027"
    is a 2027 requirement, and this reader graduates in 2029."""
    result = clf.classify("Open to students graduating in 2027.",
                          text_is_complete=True, title="Engineering Intern")
    assert result.verdict == "graduates_only"
