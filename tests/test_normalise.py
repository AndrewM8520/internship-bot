import pytest

from src.normalise import (
    locations_compatible,
    normalise_company,
    normalise_location,
    normalise_title,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Arup", "arup"),
        ("Arup Group", "arup"),
        ("ARUP Australia Pty Ltd", "arup"),
        ("Arup Pty. Ltd.", "arup"),
        ("BAE Systems Australia", "bae systems"),
        ("Boeing Australia Holdings", "boeing"),
        ("Transport for NSW", "transport for nsw"),
        ("Sydney Water", "sydney water"),
        ("The Downer Group", "downer"),
        ("Cochlear Limited", "cochlear"),
        ("ResMed Inc.", "resmed"),
        ("GHD (Australia)", "ghd"),
        ("", ""),
    ],
)
def test_normalise_company(raw, expected):
    assert normalise_company(raw) == expected


def test_company_suffix_never_empties_the_name():
    # 'Group' is a suffix, but it is also the only token here.
    assert normalise_company("Group") == "group"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Engineering Intern", "engineering intern"),
        ("Engineering Intern (Sydney)", "engineering intern"),
        ("Engineering Intern - Sydney", "engineering intern"),
        ("ENGINEERING INTERN [Req 123456]", "engineering intern"),
        ("Mechanical Vacation Student x2", "mechanical vacation student"),
        ("Vacation Student - Mechanical", "vacation student mechanical"),
        ("Junior CAD Drafter | Melbourne", "junior cad drafter"),
        ("Graduate Engineer Opportunity", "graduate engineer"),
    ],
)
def test_normalise_title(raw, expected):
    assert normalise_title(raw) == expected


def test_title_word_order_does_not_matter_for_token_sets():
    from src.normalise import title_tokens

    a = title_tokens(normalise_title("Vacation Student - Mechanical"))
    b = title_tokens(normalise_title("Mechanical Vacation Student"))
    assert a == b


@pytest.mark.parametrize(
    "raw,bucket,state",
    [
        ("Sydney", "sydney_metro", "nsw"),
        ("Australia, New South Wales, Sydney", "sydney_metro", "nsw"),
        ("Sydney CBD, Inner West & Eastern Suburbs", "sydney_metro", "nsw"),
        ("Macquarie Park", "sydney_metro", "nsw"),
        ("North Ryde NSW 2113", "sydney_metro", "nsw"),
        ("Newcastle", "nsw_regional", "nsw"),
        ("Wollongong, NSW", "nsw_regional", "nsw"),
        ("New South Wales", "nsw_regional", "nsw"),
        ("Melbourne", "other_state", "vic"),
        ("Brisbane, QLD", "other_state", "qld"),
        ("Perth", "other_state", "wa"),
        ("Victoria", "other_state", "vic"),
        ("Australia", "national", ""),
        ("Various Locations", "national", ""),
        # Three or more states means the employer runs the program
        # everywhere, not that it is in whichever one it listed first.
        # "SA, WA, NSW, QLD, VIC" is Prosple's commonest location string and
        # used to come back nsw_regional.
        ("SA, WA, NSW, QLD, VIC", "national", ""),
        ("Australia wide", "national", ""),
        ("Perth, Sydney, Brisbane + more", "national", ""),
        # Two places is a choice of two offices, not a national program.
        ("Brisbane, Melbourne (Hybrid)", "other_state", "vic"),
        ("Melbourne VIC, Sydney NSW", "sydney_metro", "nsw"),
        ("", "unknown", ""),
        ("Auckland", "unknown", ""),
    ],
)
def test_normalise_location(raw, bucket, state):
    _city, got_state, got_bucket = normalise_location(raw)
    assert got_bucket == bucket
    assert got_state == state


def test_location_compatibility_is_permissive_on_unknown():
    assert locations_compatible("sydney_metro", "unknown")
    assert locations_compatible("unknown", "other_state")
    assert locations_compatible("sydney_metro", "national")
    assert locations_compatible("sydney_metro", "sydney_metro")
    assert not locations_compatible("sydney_metro", "other_state")
    assert not locations_compatible("nsw_regional", "sydney_metro")


# -- a listing may overrule its own location field ----------------------------

class TestLocationOverride:
    """Every string here is from the live store, 2026-09-19."""

    EPPING = ("Primary Location VIC - Epping Job Description Summary Join our "
              "2027 Ignite Graduate Program! About the Role Service Stream are")

    def test_a_stated_state_overrules_adzunas_guess(self):
        """Adzuna resolved "Epping" to Epping NSW. It scored 60.3 as
        sydney_metro, third in the store, and could never merge with its
        correctly-located twin because dedupe wants compatible buckets."""
        from src.normalise import resolve_location

        wrong = "Australia, New South Wales, Sydney, Ryde Area, Epping"
        assert resolve_location(wrong)[2] == "sydney_metro"
        city, state, bucket = resolve_location(wrong, description=self.EPPING)
        assert (state, bucket) == ("vic", "other_state")

    def test_agreeing_with_the_source_changes_nothing(self):
        from src.normalise import resolve_location

        right = "Australia, Victoria, Whittlesea Area, Epping"
        assert resolve_location(right, description=self.EPPING) == \
            resolve_location(right)

    def test_the_anchor_is_the_start_of_the_ad_only(self):
        """A bare WA / SA / NT in prose is noise; a looser form of this rule
        was wrong on 9 of the 11 rows it hit."""
        from src.normalise import location_override

        prose = "Join our Sydney team. Some travel to our primary location WA site."
        assert location_override("Intern", "Acme", prose) is None

    def test_an_employer_named_for_another_country_is_offshore(self):
        from src.normalise import location_override

        assert location_override(
            "Summer Internship Program - Delivery Phase Services",
            "GHD New Zealand", "") == ("", "", "offshore")

    @pytest.mark.parametrize("company", [
        "Babcock Australia & New Zealand",
        "Penske Australia & New Zealand",
        "Fresenius Kabi Australia and New Zealand",
        "Chartered Accountants ANZ",
    ])
    def test_australia_and_new_zealand_is_an_australian_employer(self, company):
        from src.normalise import location_override

        assert location_override("Trades Assistant", company, "") is None

    def test_the_country_list_never_reads_a_location(self):
        """Adzuna suburbs include Denmark (WA) and Canada Bay (NSW)."""
        from src.normalise import resolve_location

        assert resolve_location("Australia, Western Australia, Denmark Area")[2] == \
            "other_state"
        assert resolve_location(
            "Australia, New South Wales, Sydney, Canada Bay Area, North Strathfield"
        )[2] == "sydney_metro"

    def test_offshore_is_not_surfaced_and_is_not_deleted(self):
        from src.models import Job
        from src.surfacing import is_surfaced

        job = Job(title="Summer Internship", eligibility_verdict="unknown",
                  role_level="student", relevance="relevant",
                  location_bucket="offshore")
        assert not is_surfaced(job)
        job.location_bucket = "unknown"
        assert is_surfaced(job)


def test_a_country_in_the_company_name_does_not_outvote_a_real_location():
    """A legal entity name is not a workplace (live rows, 2026-09-19)."""
    from src.normalise import resolve_location

    assert resolve_location("Adelaide, SA", company="TeamViewer Germany GmbH",
                            title="Intern, Marketing Coordinator")[2] == "other_state"
    assert resolve_location("Perth, WA", company="Barminco USA",
                            title="Barminco HD Fitters USA")[2] == "other_state"
    assert resolve_location("", company="GHD New Zealand",
                            title="Summer Internship Program")[2] == "offshore"


def test_equal_length_names_are_tried_in_a_fixed_order():
    """The vocabularies are sets and Python randomises string hashing per
    process, so ordering by length alone made the city of "Botany, Sydney
    NSW" depend on the interpreter's seed."""
    from src.normalise import _longest_first

    assert _longest_first({"sydney", "botany", "north sydney", "ryde"}) == [
        "north sydney", "botany", "sydney", "ryde"]
    assert normalise_location("Botany, Sydney NSW") == ("botany", "nsw", "sydney_metro")
    assert normalise_location("Mascot, Sydney NSW (Hybrid)")[0] == "mascot"


@pytest.mark.parametrize("text,bucket", [
    ("Australia", "national"),
    ("Remote", "national"),
    ("Work from home", "national"),
    ("Western Australia", "other_state"),      # a state, not the country
    ("Remote, NSW", "nsw_regional"),           # the state it names wins
])
def test_national_terms_only_answer_when_no_state_does(text, bucket):
    assert normalise_location(text)[2] == bucket


@pytest.mark.parametrize("text,expected", [
    # Adzuna's area array for a job in Ulverstone, Tasmania. The NSW Central
    # Coast used to win, and a Tasmanian casual job reached the digest as
    # commutable.
    ("Australia, Tasmania, Central Coast, Ulverstone", ("", "tas", "other_state")),
    ("Australia, Western Australia, Perth Region, Liverpool", ("perth", "wa", "other_state")),
    ("Australia, Queensland, Brisbane Region, Ryde", ("brisbane", "qld", "other_state")),
    ("Newcastle, VIC", ("", "vic", "other_state")),
    # NSW named, or no state named: unchanged.
    ("Australia, New South Wales, Central Coast, Gosford", ("central coast", "nsw", "nsw_regional")),
    ("Central Coast NSW", ("central coast", "nsw", "nsw_regional")),
    ("Liverpool", ("liverpool", "nsw", "sydney_metro")),
    ("Sydney NSW or Melbourne VIC", ("sydney", "nsw", "sydney_metro")),
])
def test_a_named_state_outranks_a_suburb_that_shares_a_name(text, expected):
    assert normalise_location(text) == expected


@pytest.mark.parametrize("a,b", [
    ("EQUANS ANZ", "Equans"),
    ("Anduril Industries", "Anduril"),
    ("Cummins Asia Pacific", "Cummins Inc."),
    ("Motion APAC", "Motion Asia Pacific"),
])
def test_a_regional_tail_does_not_split_one_employer(a, b):
    assert normalise_company(a) == normalise_company(b)


# Issue #5: the digest of 12 December showed one AGL internship three times.
@pytest.mark.parametrize("raw", ["AGL", "AGL Energy", "AGL Energy Limited", "AGL Energy Pty Ltd"])
def test_a_known_alias_is_one_employer(raw):
    assert normalise_company(raw) == "agl"


def test_an_alias_is_listed_not_inferred():
    # Dropping "energy" in general would merge employers that really differ.
    assert normalise_company("Origin Energy") == "origin energy"


def test_a_programs_full_name_matches_its_acronym():
    assert normalise_title("Industrial Work Experience - Engineering Internship") == \
        normalise_title("IWE - Engineering Intern") == "iwe engineering intern"


# Issue #5: "Richmond, NSW" was filed regional, so the same Airbus internship
# from Adzuna ("Richmond, Hawkesbury Area", Sydney) never merged with it.
@pytest.mark.parametrize("text,bucket", [
    ("Richmond, NSW", "sydney_metro"),
    ("Marrickville, NSW (On-site)", "sydney_metro"),
    ("Erskine Park NSW", "sydney_metro"),
    ("Australia & New Zealand · Engadine, NSW", "sydney_metro"),
    # The same names elsewhere, or with no state, are not Sydney.
    ("Richmond, VIC", "other_state"),
    ("Fairfield, QLD", "other_state"),
    ("Richmond", "unknown"),
    ("Fairfield", "unknown"),
    # Word boundaries: "Austral" is a suburb, not the start of "Australia".
    ("New South Wales, Australia", "nsw_regional"),
    ("Helensburgh, NSW", "nsw_regional"),           # Wollongong's
])
def test_a_sydney_suburb_counts_when_nsw_is_named(text, bucket):
    assert normalise_location(text)[2] == bucket
