"""Relevance: is the role in his field?

Cases are real titles from the live store, including the ones that survived
the first two gates.
"""

import pytest

from src.config import load_config
from src.relevance import RelevanceClassifier

CLASSIFIER = RelevanceClassifier(load_config())


def level(title: str, description: str = "", company: str = "") -> str:
    return CLASSIFIER.classify(title, description, company).level


class TestInField:
    @pytest.mark.parametrize("title", [
        "Engineering Intern - Mechatronics",
        "Junior CAD Drafter (Casual)",
        "Workshop Assistant - Prototyping Lab",
        "Cadet Drafter",
        "2026/27 Student Engineer - Transit",
        "Robotics Cadetship",
        "Manufacturing Trainee",
        "Electrical Apprentice",
    ])
    def test_recognised(self, title):
        assert level(title) == "relevant"

    def test_the_informal_market_vocabulary_counts(self):
        """PLAN.md s2.2: fabrication shops and prototyping labs rarely say
        'mechatronics'."""
        for title in ("Workshop Hand", "Laboratory Assistant",
                      "Machining Assistant", "Maintenance Assistant"):
            assert level(title) == "relevant", title


class TestTheRolesThatPromptedThis:
    @pytest.mark.parametrize("title", [
        "Chef de Cuisine",
        "Junior Kitchen Hand",
        "Marketing & Communications Intern",
        "Sales Support Intern",
        "Teaching Positions Semester 2 2026",
        "Nursing Student Placement",
        "Junior Legal Assistant",
    ])
    def test_off_field_roles_are_rejected(self, title):
        assert level(title) == "off_topic"

    def test_a_finance_traineeship_is_not_engineering(self):
        assert level("2027 Sydney Banking Traineeship") == "off_topic"


class TestEscapeHatches:
    def test_a_watchlist_employer_needs_no_discipline_word(self):
        """'Internship (Grid Solutions)' at Siemens names no discipline at
        all. The watchlist exists precisely because those companies do the
        work he wants."""
        assert level("Internship (Grid Solutions)", company="siemens") == "watchlist"

    def test_the_watchlist_beats_an_off_topic_title(self):
        assert level("Marketing Intern", company="cochlear") == "watchlist"

    def test_a_discipline_word_in_the_title_beats_an_off_topic_one(self):
        """'Mechanical Engineering Intern, Medical Devices' is relevant."""
        assert level("Mechanical Engineering Intern - Medical Devices") == "relevant"


class TestRejectionRequiresTheTitle:
    def test_a_description_can_only_ADD_relevance(self):
        assert level("Summer Program 2027",
                     "You will work on CAD models and test rigs.") == "relevant"

    def test_a_description_cannot_reject(self):
        """Scanning descriptions for negatives rejected a real traineeship on
        the word 'financial' in boilerplate, and `\\bhr\\b` matched '8 hr
        shifts'."""
        assert level("MPU Trainee", "Rotating 8 hr shifts. Financial "
                                    "services provided.") == "unclear"

    def test_silence_is_unclear_not_off_topic(self):
        result = CLASSIFIER.classify("2026/27 Internship Pool")
        assert result.level == "unclear"
        assert "neither" in result.evidence


class TestConfigurable:
    def test_include_patterns_can_be_widened(self):
        from src.config import Config
        config = Config({"relevance": {"include": [r"\bwidget\b"]},
                         "keywords": {}, "watchlist": {}})
        assert RelevanceClassifier(config).classify("Widget Intern").level == "relevant"
