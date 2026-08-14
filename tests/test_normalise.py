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
