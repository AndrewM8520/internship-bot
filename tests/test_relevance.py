"""Relevance: is the role in my field?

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
        """docs/plan.md s2.2: fabrication shops and prototyping labs rarely say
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
        work I want."""
        assert level("Internship (Grid Solutions)", company="siemens") == "watchlist"

    def test_the_watchlist_does_not_rescue_a_title_naming_another_field(self):
        """Reversed 2026-09-19, on the data. This asserted `watchlist`, and
        the seven live rows that rule admitted were Legal Counsel, Consumer
        Marketing, Customer Service x2, Finance Intern x2 and a Clinical Trial
        Assistant -- the last of which was the best-scoring listing in the
        store. The hatch is for a title that is silent about the field."""
        assert level("Marketing Intern", company="cochlear") == "off_topic"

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
        # First person, like the rest of the repo (issue #7).
        assert "my field" in result.evidence and "his" not in result.evidence


class TestWordBoundaries:
    """"Word boundaries in the keyword lexicons are load-bearing." The
    config terms reach score.py wrapped in boundaries and reached this gate
    as bare substrings, so short discipline terms matched inside ordinary
    words and the rows walked through the third gate."""

    @pytest.mark.parametrize("title", [
        "Academic Support Officer",          # cad
        "Feasibility Analyst",               # fea
        "Inventory Assistant",               # inventor
        "Senior Contracts Administrator",    # cad, in "Administrator"
        "Arcade Attendant",                  # cad
    ])
    def test_a_discipline_term_does_not_match_inside_a_word(self, title):
        assert level(title) != "relevant"

    def test_instrumental_is_boilerplate_not_instrumentation(self):
        """"You will be instrumental in shaping our team" appears in a large
        share of ads, and it was firing the description pass of this gate."""
        assert level("Customer Success Intern",
                     "You will be instrumental in shaping our team.") == "unclear"
        assert level("Instrumentation Technician Intern") == "relevant"

    @pytest.mark.parametrize("title", [
        "Junior CAD Drafter (Casual)",
        "R&D Assistant",
        "3D Printing Technician - Casual",
        "PLC Programming Intern",
    ])
    def test_the_terms_still_match_as_whole_words(self, title):
        """Including the ones whose own punctuation makes `\\b` assert the
        wrong thing at one end -- "r&d", "3d printing"."""
        assert level(title) == "relevant"


class TestWatchlistMatching:
    """src/watchlist.py exists so this gate and src/score.py cannot drift.
    They shared the list but not the matcher: raw containment here made
    "abbott" -- a real AU medical-device employer -- a match for `abb`,
    relevant by definition and gate bypassed, while score.py's boundary-safe
    reader disagreed and paid it no watchlist bonus."""

    def test_a_longer_company_name_is_not_a_watchlist_employer(self):
        assert level("Office Junior", company="abbott") != "watchlist"
        assert level("Office Junior", company="cabbage patch kids") != "watchlist"

    def test_the_real_employer_still_matches(self):
        assert level("Office Junior", company="abb") == "watchlist"
        assert level("Office Junior", company="abb australia") == "watchlist"

    def test_this_gate_and_the_scorer_agree(self):
        from src.score import Scorer

        scorer = Scorer(load_config())
        for company in ("abb", "abb australia", "abbott", "cabbage patch kids",
                        "cochlear", "cochlear limited", "", "arup"):
            assert (level("Office Junior", company=company) == "watchlist") \
                is scorer.is_watchlisted(company), company


class TestConfigurable:
    def test_include_patterns_can_be_widened(self):
        from src.config import Config
        config = Config({"relevance": {"include": [r"\bwidget\b"]},
                         "keywords": {}, "watchlist": {}})
        assert RelevanceClassifier(config).classify("Widget Intern").level == "relevant"


class TestPlacementBrokers:
    """DECIDED 2026-09-19: filed. They sell placements and title each one like
    a vacancy, so they pass every gate; five of the thirty best-scoring
    surfaced rows that day were theirs."""

    @pytest.mark.parametrize("company", [
        "premium graduate placements", "study and work", "readygrad",
        "career panacea", "gradability", "ace talent recruitment",
    ])
    def test_a_broker_is_filed_however_good_the_title(self, company):
        assert level("Mechanical Engineering Intern", "", company) == "broker"

    def test_the_evidence_names_the_broker_and_where_the_list_lives(self):
        result = CLASSIFIER.classify("Mechanical Engineer Internship", "",
                                     "premium graduate placements australia")
        assert result.evidence == (
            "pay-to-intern broker: premium graduate placements "
            "(config brokers.names)"
        )

    def test_matching_is_whole_word(self):
        """The `abb` / "abbott" lesson, applied before it bites."""
        assert level("Engineering Intern", "", "readygrade consulting") == "relevant"
        assert level("Engineering Intern", "", "study and works") == "relevant"

    def test_broker_is_not_surfaced(self):
        from src.relevance import SURFACED_RELEVANCE

        assert "broker" not in SURFACED_RELEVANCE

    def test_no_configured_brokers_is_a_no_op(self):
        bare = RelevanceClassifier(None)
        assert bare.classify("Engineering Intern", "", "readygrad").level == "relevant"


class TestATitleThatNamesAnotherJob:
    """Admin, clinical and teaching titles admitted by a discipline word that
    sat beside them. Every title here is from the live store, 2026-09-19."""

    @pytest.mark.parametrize("title, description", [
        ("Junior Administration Assistant",
         "Air Dinkum Mechanical Services is seeking a junior..."),
        ("Engineering Administrative Assistant", ""),
        ("Trainee Business Administrator", "support our design and construct team"),
        ("Medical Laboratory Assistant - Pathology Collector / Phlebotomist", ""),
        ("Laboratory Assistant - Specimen Reception", ""),
        ("Dental Laboratory Assistant (522430)", ""),
        ("Trainer/ Assessor - Electrical", ""),
        ("Casual Teacher (Auto Mechanical - NSW based)", ""),
        ("Receptionist Administration Assistant", "mechanical workshop"),
        ("Future Student Communications Coordinator", "marketing automation"),
        ("Future Student Advisor", "Faculty of Engineering"),
    ])
    def test_it_is_filed_whatever_discipline_word_is_nearby(self, title, description):
        assert level(title, description) == "off_topic"

    def test_the_evidence_says_so(self):
        result = CLASSIFIER.classify("Engineering Administrative Assistant")
        assert result.evidence == 'title names another job: "Administrative"'

    def test_not_even_a_watchlist_employer_rescues_it(self):
        """The hatch is for titles SILENT about the field. This one is not."""
        assert level("Administration Assistant", "", "cochlear") == "off_topic"
        assert level("Internship (Grid Solutions)", "", "siemens") == "watchlist"

    @pytest.mark.parametrize("title", [
        # IT stays in (DECIDED 2026-08-12), so `administrator` is not vetoed.
        "Network Administrator Intern",
        "Systems Administrator - Graduate Intern",
        # The informal market docs/plan.md s2.2 targets on purpose.
        "Laboratory Assistant",
        "Workshop Assistant",
        "Trade Assistant - Fabrication",
        # Hands-on work in the title overrides the veto.
        "Workshop & Administration Assistant",
        # A student engineering job, whatever "ambassador" suggests.
        "University of New South Wales MATLAB Student Ambassador",
        # Can be a signals role.
        "Communications Officer - Defence",
    ])
    def test_what_is_deliberately_not_vetoed(self, title):
        assert level(title, "engineering workshop") == "relevant"

    def test_the_list_is_replaceable_from_config(self):
        from src.config import Config

        none = RelevanceClassifier(Config({"relevance": {"title_veto": []}}))
        assert none.classify("Engineering Administrative Assistant").level == "relevant"


class TestTheWatchlistHatchIsForSilentTitles:
    def test_a_title_naming_another_field_is_not_rescued(self):
        assert level("Finance Intern", "", "boeing") == "off_topic"
        assert level("Clinical Trial Assistant", "", "cochlear") == "off_topic"

    def test_a_silent_title_still_is(self):
        assert level("Internship (Grid Solutions)", "", "siemens") == "watchlist"
        assert level("Summer Intern", "", "cochlear") == "watchlist"

    def test_a_discipline_word_in_the_title_still_wins(self):
        assert level("Mechanical Engineering Intern, Clinical Devices", "",
                     "cochlear") == "watchlist"


class TestTechTitles:
    """DECIDED 2026-10-05: I want software / data / AI internships, and
    they must not depend on the title happening to say "engineer"."""

    @pytest.mark.parametrize("title", [
        "Machine Learning & Data Science Internship",
        "Data Analyst Internship",
        "IT Intern",
        "AI Internship",
        "Summer Intern Program: Technology & AI - Advanced Analytics",
        "Web Developer Internship",
        "Software Intern",
        "Cyber Security Cadet",
        "Internships in IT, AI, Finance, Business, Paralegal, Innovation",
    ])
    def test_tech_titles_are_relevant(self, title):
        assert level(title) == "relevant"

    @pytest.mark.parametrize("description", [
        "Join our data-driven team. We use AI and software to delight customers.",
        "You will work with our IT team and a data analyst.",
        "Software experience desirable. Programming not required.",
    ])
    def test_the_same_words_in_a_description_do_not_pass(self, description):
        assert level("Operations Intern", description) == "unclear"

    @pytest.mark.parametrize("title", [
        "Make it happen: Operations Intern",      # the pronoun, not IT
        "Retail Trainee",                         # "ai" inside a word
        "Aide to the Principal",
    ])
    def test_ai_and_it_are_whole_upper_case_words(self, title):
        assert level(title) != "relevant"

    def test_a_vetoed_title_stays_vetoed(self):
        assert level("IT Administration Assistant") == "off_topic"


class TestHisDisciplines:
    """DECIDED 2026-10-18: mechanical, electrical / electronic and software;
    the civil family is filed. Industries are never disciplines."""

    @pytest.mark.parametrize("title", [
        "Summer Internship - Civil", "Intern Civil Design Engineer",
        "Vacation Student | Structural Engineering - Buildings",
        "Summer Internship - Geotechnical Engineering",
        "Summer Internships - Environmental Engineering",
        "Student/Graduate Engineer (Road Access)", "Traffic Engineering Internship",
        "Summer Vacation Programme - Civil Engineering",     # not "programming"
    ])
    def test_civil_family_is_filed(self, title):
        assert level(title) == "off_topic"

    @pytest.mark.parametrize("title", [
        "Undergraduate Engineers (Civil & Electrical)",
        "Summer Internship - Mechanical (Hydraulic Engineering)",
        "Civil Systems Software Developer",
    ])
    def test_a_title_naming_my_discipline_too_stays(self, title):
        assert level(title) == "relevant"

    @pytest.mark.parametrize("title", [
        "Field Service Engineer - Mining", "Vacation Student : Mining Engineer",
        "Energy Systems Intern", "Summer Vacation Program - Process Engineer",
        "Hydraulic Trades Assistant", "2026/27 Student Engineer - Rail",
    ])
    def test_industries_and_two_way_words_are_not_filed_as_another_discipline(self, title):
        # "I'd still like roles in mining or energy... that's more the
        # industry than the role." Hydraulic and rail go both ways. A title
        # silent about field stays `unclear`, as before -- this rule must
        # simply not be what files it.
        result = CLASSIFIER.classify(title)
        assert "another discipline" not in result.evidence
        assert result.level != "off_topic"

    def test_council_engineer_with_no_discipline_is_civil(self):
        assert level("Cadet Engineer", company="knox city council") == "off_topic"
        assert level("Student Engineers x 2", company="randwick city council") == "off_topic"

    def test_council_rule_needs_an_engineer_and_no_discipline(self):
        assert level("Engineering Trades Assistant - Workshop",
                     company="lake macquarie city council") == "relevant"
        assert level("Electrical Cadet Engineer", company="penrith city council") == "relevant"
        assert level("Cadet Engineer", company="arup") == "watchlist"


class TestTechnicalFactoryWorkOnly:
    @pytest.mark.parametrize("title", [
        "Cabinet Maker / Assembler", "IKEA Handyman/Assembler",
        "Furniture Assemblers – Multiple NSW Locations",
        "Production Operators / Packing Operators (Pharmaceutical Factory)",
        "Food Production Operator",
    ])
    def test_non_technical_production_is_filed(self, title):
        assert level(title) == "off_topic"

    @pytest.mark.parametrize("title", [
        "Electrical Production Assembler", "Production Operators",
        "Production Workers/Assemblers - Electronics",
    ])
    def test_technical_production_stays(self, title):
        assert level(title) == "relevant"

    def test_packaging_is_not_packing(self):
        assert level("Packaging Machine Technician") != "off_topic"

    def test_data_analysis_counts(self):
        assert level("Geophysical and Geotechnical Data Analysis Intern") == "relevant"
