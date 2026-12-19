"""Role-level classification.

Cases are real titles from the live store, including the ones that prompted
this classifier to exist.
"""

import pytest

from src.rolelevel import RoleLevelClassifier

CLASSIFIER = RoleLevelClassifier()


def level(title: str, description: str = "") -> str:
    return CLASSIFIER.classify(title, description).level


class TestStudentRoles:
    @pytest.mark.parametrize("title", [
        "Engineering Intern - Mechatronics",
        "2026 Engineering Summer Internship Program",
        "Vacation Program - Engineering (2027)",
        "2026/27 Student Engineer - Transit",
        "Undergraduate Engineer - Robotics",
        "Robotics Cadetship",
        "Cadet Civil Technical Officer",
        "Work Experience Placement",
        "Mechanical Engineering Internships",
        "Summer Internship - Acoustics Engineering",
        "Trainee Engineering Technician",
    ])
    def test_recognised(self, title):
        assert level(title) == "student"

    def test_a_professional_noun_does_not_beat_a_cadetship(self):
        """'Cadet Civil Technical Officer' is a cadetship that happens to
        contain 'officer'. Student is checked first, on purpose."""
        assert level("Cadet Civil Technical Officer") == "student"


class TestEntryRoles:
    @pytest.mark.parametrize("title", [
        "Junior CAD Drafter (Casual)",
        "Workshop Assistant - Prototyping Lab",
        "Lab Assistant",
        "Entry-Level Design Drafter",
        "Work Ready Virtual Experience Program",
        # Plural: an employer filling several of the same opening titles it
        # that way, and the singular pattern matched none of them. These
        # reached the digest only through the description rescue, so
        # narrowing that rescue is what exposed the gap.
        "Trade Assistants",
        "Workshop trade assistants (Canning Vale)",
        "BOILERMAKER'S/TRADE ASSISTANTS",
    ])
    def test_recognised(self, title):
        """docs/plan.md s2.2's informal market: small shops hire first-years as
        casual CAD and workshop help and never say 'internship'."""
        assert level(title) in ("entry", "student")

    def test_a_senior_title_is_still_senior_in_the_plural(self):
        """student -> professional -> entry is load-bearing: widening the
        entry lexicon must not start claiming titles a stronger level owns."""
        assert level("Senior Project Assistants") == "professional"
        assert level("Research Assistants - Vacation Program") == "student"


class TestTheRolesThatPromptedThis:
    @pytest.mark.parametrize("title", [
        "Senior Anthropologist",
        "Senior Principal Mechanical Engineer",
        "Lead Automation Engineer",
        "Engineering Manager",
        "Principal Consultant - Robotics",
        "Maintenance Fitter",
        "Aircon HVAC Electrician",
        "Calibration & Workshop Technician",
        "Head of Engineering",
        "Automation Specialist",
    ])
    def test_professional_roles_are_identified(self, title):
        assert level(title) == "professional"

    @pytest.mark.parametrize("title", [
        "Electrical Engineer",
        "Software Engineer",
        "Geotechnical Engineer",
        "Systems Test Engineer",
        "Hardware Engineer",
    ])
    def test_bare_professional_titles_fall_to_unclear_not_student(self, title):
        """These carry no seniority marker at all, which is exactly why they
        slipped through. For a first year, absence of a student signal is
        itself the answer -- an employer advertising student work says so."""
        assert level(title) == "unclear"

    def test_graduate_roles_are_separated(self):
        assert level("Graduate Engineer - Mechanical") == "graduate"
        assert level("Graduate Electrical Engineer – Earthing & Bonding") == "graduate"


class TestDescriptionFallback:
    def test_an_internship_hidden_in_the_body_is_rescued(self):
        result = CLASSIFIER.classify(
            "Mechanical Engineering - Summer 2027",
            "A 12 week internship based in our Sydney office.",
        )
        assert result.level == "student"
        assert result.from_title is False

    def test_the_body_cannot_promote_a_senior_role(self):
        """'Senior Engineer' whose text mentions 'our graduate program' is
        still a senior role."""
        assert level(
            "Senior Mechanical Engineer",
            "See also our graduate program and student internships.",
        ) == "professional"

    def test_the_body_is_not_consulted_when_the_title_answers(self):
        assert CLASSIFIER.classify(
            "Engineering Intern", "Senior candidates also welcome"
        ).from_title is True


class TestTheDescriptionLexiconIsNarrower:
    """The rescue is right; trusting the whole TITLE lexicon in prose was
    not. Each of these promoted a possibly-professional listing through the
    role gate on wording that says nothing about the role -- the expensive
    direction, because a wrongly surfaced professional role costs attention
    every week."""

    @pytest.mark.parametrize("description", [
        "Casual dress code and a great culture.",
        "We offer scholarship opportunities to staff.",
        "Flexible part-time options are available.",
        "Weekend work is occasionally required.",
        "You will support the placement of equipment on site.",
        "Reporting to a junior partner in the practice.",
    ])
    def test_incidental_prose_does_not_promote(self, description):
        assert level("Mechanical Engineer", description) == "unclear"

    @pytest.mark.parametrize("description", [
        "A 12 week internship based in our Sydney office.",
        "This cadetship runs across two years of your degree.",
        "Work experience placements for students.",
        "Our summer program runs from November.",
        "Applications for the vacation program close in August.",
        "No prior experience is required.",
        "This is an entry-level opening.",
    ])
    def test_the_arrangement_itself_is_still_rescued(self, description):
        assert level("Mechanical Engineer", description) in ("student", "entry")


class TestEvidence:
    def test_every_verdict_carries_its_reason(self):
        for title in ("Engineering Intern", "Senior Engineer", "Software Engineer"):
            assert CLASSIFIER.classify(title).evidence

    def test_evidence_names_the_matched_phrase(self):
        assert "intern" in CLASSIFIER.classify("Engineering Intern").evidence.lower()


class TestConfigurable:
    def test_patterns_can_be_overridden_without_touching_code(self):
        from src.config import Config
        config = Config({"role_level": {"patterns": {"student": [r"\bwidget\b"]}}})
        classifier = RoleLevelClassifier(config)
        assert classifier.classify("Widget Handler").level == "student"
        # Untouched levels keep their defaults.
        assert classifier.classify("Senior Engineer").level == "professional"


class TestOrderingIsLoadBearing:
    """student → professional → entry. The entry signals are the weak ones."""

    def test_a_senior_part_time_role_is_still_senior(self):
        """Checking entry first would read 'part-time' and call this junior."""
        assert level("Senior Mechanical Engineer (Part-Time)") == "professional"

    def test_an_assistant_manager_is_not_an_entry_role(self):
        assert level("Assistant Engineering Manager") == "professional"

    def test_a_part_time_lab_role_is_entry(self):
        """docs/plan.md s2.2: this is the shape of work a first year actually
        gets, and it says neither intern nor junior."""
        assert level("Lab Operations Associate (Part-Time)") == "entry"

    def test_a_student_signal_still_beats_a_professional_noun(self):
        assert level("Cadet Civil Technical Officer") == "student"
        assert level("Trainee Engineering Technician") == "student"

    def test_a_graduate_program_is_not_promoted_to_entry(self):
        """Eligibility files these as graduates_only for the 2028 calendar;
        role level must not contradict that by calling them entry."""
        assert level("Graduate Engineering Program 2027") == "graduate"


class TestTradeApprenticeshipsAreFiled:
    """DECIDED 2026-09-19. `apprentice` was a STUDENT marker, and 424 of the
    1,053 surfaced rows that day were Apprentice Welder / Boilermaker /
    Maintenance Fitter -- a four-year trade qualification, not summer work
    for an engineering undergraduate. Titles below are from the live store."""

    @pytest.mark.parametrize("title", [
        "Engineering Apprentices",
        "Apprenticeships - 2027 Intake!",
        "Apprentice Mechanical Fitter",
        "Apprenticeship - Boilermaker",
        "Apprentice Electrician",
        "Automotive Light Vehicle Mechanic Apprenticeship (1st Year)",
        "Mechanical Engineering (Machinist) Apprenticeship",
    ])
    def test_a_title_whose_only_student_word_is_apprentice(self, title):
        assert level(title) == "apprentice"

    def test_apprentice_is_not_surfaced(self):
        from src.rolelevel import SURFACED_LEVELS

        assert "apprentice" not in SURFACED_LEVELS

    def test_it_reads_as_apprentice_not_professional(self):
        """Filed either way, but the sheet should say why: checked before the
        professional nouns, or "fitter" / "electrician" claim it first."""
        result = RoleLevelClassifier().classify("Apprentice Maintenance Fitter")
        assert (result.level, result.evidence) == ("apprentice", 'title: "Apprentice"')

    @pytest.mark.parametrize("title", [
        "2027 Cadets, Apprentices, Trainees Intake",
        "Apprenticeship and Traineeship Pathways - Expression of Interest",
        "Engineering Apprentice/Cadet",
    ])
    def test_a_cadet_or_trainee_marker_still_wins(self, title):
        """Council intakes advertise all three in one title. Only a title
        whose ONLY student-ish word is "apprentice" is filed as one."""
        assert level(title) == "student"

    @pytest.mark.parametrize("title", [
        "Engineering Cadet", "Trainee Lab Technician", "Trainee Drafter",
    ])
    def test_cadets_and_trainees_are_untouched(self, title):
        assert level(title) == "student"

    @pytest.mark.parametrize("title", [
        "Boilermaker", "Workshop Leading Hand", "Trainer/ Assessor - Electrical",
    ])
    def test_a_description_mentioning_apprentices_rescues_nothing(self, title):
        """14 surfaced rows were professional trade roles rescued to `student`
        because the ad mentioned supervising apprentices."""
        text = "You will mentor our apprentices and support the apprenticeship program."
        assert level(title, text) not in ("student", "entry")


def test_coop_needs_a_left_boundary():
    assert level("Scoop Operator") != "student"
    assert level("Engineering Co-op") == "student"
    assert level("Mechanical Coop Student") == "student"


class TestFullTimeSection:
    """DECIDED 2026-10-05: a job board's own Full-time section outranks a
    weak entry word in the title. See src/parsers/macquarie.py."""

    FULL = "Full-time listing from MQ Student Employment"

    def test_junior_in_the_full_time_section_is_not_student_work(self):
        assert level("Junior Project Engineer", self.FULL) == "professional"
        assert level("Media Relations Assistant", self.FULL) == "professional"

    def test_the_same_title_elsewhere(self):
        # Was `entry` until 2026-11-17, when full-time junior roles were
        # filed as graduate work wherever they come from (my call).
        assert level("Junior Project Engineer") == "graduate"
        assert level("Junior Project Engineer",
                     "Casual and part-time listing from MQ Student Employment") == "entry"

    def test_a_student_title_in_the_full_time_section_survives(self):
        assert level("Student Urban Planner (Town Planning)", self.FULL) == "student"
        assert level("Graduate Teacher Intern - Wyvern", self.FULL) == "student"

    def test_graduate_and_silent_titles_are_as_before(self):
        assert level("Graduate Accountant", self.FULL) == "graduate"
        assert level("Physiotherapist", self.FULL) == "unclear"

    def test_prose_about_full_time_work_is_not_the_section(self):
        assert level("Junior Drafter", "This is a full-time role in our Sydney office.") == "entry"


class TestCasualTechnician:
    """DECIDED 2026-10-18: a casual / part-time technician is student work;
    a casual licensed trade or anything senior is not."""

    @pytest.mark.parametrize("title", [
        "Casual Laboratory Technician", "Laboratory Technician, Part-Time",
        "Service Technician (Casual)", "Casual LED Digital Sign Technician",
    ])
    def test_casual_technician_is_entry(self, title):
        assert level(title) == "entry"

    @pytest.mark.parametrize("title,want", [
        ("Technician", "professional"),
        ("Senior Technician (Casual)", "professional"),
        ("Casual Electrician", "professional"),
        ("Maintenance Fitter - Part Time", "professional"),
        ("Technician Manager (Casual)", "professional"),
    ])
    def test_the_rest_is_unchanged(self, title, want):
        assert level(title) == want


class TestInternationalSection:
    INTL = "Jobs open to international students listing from MQ Student Employment"

    def test_silent_title_in_the_section_is_entry(self):
        assert level("Electronics Tester and Assembler", self.INTL) == "entry"

    def test_title_signals_still_win(self):
        assert level("Graduate Trader 2027", self.INTL) == "graduate"
        assert level("Account executive (Engineering services)", self.INTL) == "professional"

    def test_prose_about_international_students_is_not_the_section(self):
        assert level("Assembler", "This role is open to international students.") == "unclear"
