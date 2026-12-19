"""Normalisation of company / title / location.

Pure functions, no I/O. Originals are always retained for display; these
outputs exist only for matching.

`NORM_VERSION` is stored on every row. When it changes, store.migrate_norms()
re-normalises rows IN PLACE with their `id` preserved, then re-runs matching to
merge any newly-discovered duplicates. That migration path is the whole reason
the primary key is a surrogate rather than a content hash.
"""

from __future__ import annotations

import re

#: 2 (2026-08-14): a location naming three or more states is `national`
#: rather than whichever state happened to be listed first.
#: 3 (2026-09-19): the listing may overrule its own location field
#: (location_override): a state stated at the top of the ad, or an employer
#: named for another country.
#: 4 (2026-11-13): a location that NAMES another state is in that state, even
#: when a suburb in it shares a name with one in NSW; and a company's regional
#: tail ("ANZ", "Asia Pacific", "Industries") no longer splits one employer
#: into two.
#: 5 (2026-12-19, issue #5): known aliases of one employer share a name
#: ("AGL Energy" is "agl"), and a program's spelled-out name matches its
#: acronym in a title ("Industrial Work Experience" is "iwe"); and 25
#: Greater Sydney suburbs are Sydney when the listing names NSW
#: ("Richmond, NSW" was filed regional).
NORM_VERSION = 5

_PUNCT = re.compile(r"[^\w\s&+/-]")
_WS = re.compile(r"\s+")
_BRACKETED = re.compile(r"[\(\[\{][^\)\]\}]*[\)\]\}]")
_REQ_NUMBER = re.compile(r"\b(?:req|job|ref|id)?[#-]?\d{4,}\b|\br\d{5,}\b")

# Stripped from the END of a company name, repeatedly.
_COMPANY_SUFFIXES = {
    "pty", "ltd", "ltd.", "limited", "inc", "inc.", "incorporated", "llc",
    "plc", "corp", "corporation", "co", "group", "holdings", "australia",
    "australian", "aus", "au", "nz", "international", "global", "services",
    # 2026-11-13. One job, three rows, three digest slots: "Equans", "EQUANS
    # ANZ" and "Equans France" posted the same internship, and "Anduril"
    # / "Anduril Industries", "Cummins Inc." / "Cummins Asia Pacific" did the
    # same. The region or the legal style is not part of who the employer is.
    "anz", "apac", "asia", "pacific", "industries",
}

# One employer under two names, by the name left after the suffixes go.
# 2026-12-19 (issue #5): "AGL" and "AGL Energy" posted one internship and
# the digest showed it twice. Listed by hand, never a general rule: dropping
# "energy" everywhere would merge companies that really are different.
_COMPANY_ALIASES = {
    "agl energy": "agl",
}

# Collapsed to a single token so that "Engineering Internship" and
# "Engineering Intern" survive a token-set comparison. Targeted synonyms beat
# a stemmer here: the vocabulary is small and a stemmer would mangle
# "engineering" -> "engineer", losing a real distinction.
_TITLE_SYNONYMS = {
    "internships": "intern",
    "internship": "intern",
    "interns": "intern",
    "vacationer": "vacation",
    "vacationers": "vacation",
    "vacations": "vacation",
    "cadetship": "cadet",
    "cadetships": "cadet",
    "cadets": "cadet",
    "trainees": "trainee",
    "traineeship": "trainee",
    "students": "student",
    "graduates": "graduate",
    "engineers": "engineer",
    "assistants": "assistant",
    "apprenticeship": "apprentice",
    "apprentices": "apprentice",
    "undergrad": "undergraduate",
    "undergraduates": "undergraduate",
    "mechatronic": "mechatronics",
    "roles": "role",
    "technicians": "technician",
    "drafters": "drafter",
    "draftsperson": "drafter",
    "draughtsman": "drafter",
}

# A program's full name, collapsed to the short form employers also use, so
# the two survive a token-set comparison. 2026-12-19 (issue #5): AGL posted
# "IWE - Engineering Intern" and "Industrial Work Experience - Engineering
# Internship" for one program, and the digest showed both. Phrase to
# acronym, not the reverse: one token is one idea, and three would outweigh
# the rest of a short title.
_TITLE_PHRASES = {
    "industrial work experience": "iwe",
}

_TITLE_FILLER = {
    "opportunity", "opportunities", "position", "positions", "role", "roles",
    "vacancy", "vacancies", "new", "urgent", "hiring", "wanted", "immediate",
    "multiple", "various", "x2", "x3", "x4", "fulltime", "parttime",
}

_SYDNEY_METRO = {
    "sydney", "parramatta", "chatswood", "north shore", "northern beaches",
    "macquarie park", "north ryde", "ryde", "liverpool", "penrith",
    "blacktown", "bankstown", "botany", "alexandria", "mascot", "silverwater",
    "wetherill park", "seven hills", "homebush", "rhodes", "norwest",
    "baulkham hills", "castle hill", "hornsby", "manly", "bondi", "randwick",
    "kogarah", "hurstville", "sutherland", "cronulla", "campbelltown",
    "eastern creek", "smithfield", "rydalmere", "lane cove", "artarmon",
    "st leonards", "crows nest", "frenchs forest", "brookvale", "mona vale",
    "marsden park", "moorebank", "ingleburn", "villawood", "auburn",
    "granville", "st marys", "camperdown", "surry hills", "pyrmont",
    "north sydney", "western sydney", "greater western sydney",
}

# Greater Sydney suburbs that count as Sydney only when the listing also
# names NSW. 2026-12-19 (issue #5): "Richmond, NSW" fell through to the
# state rule and was filed regional, while Adzuna filed the same Airbus
# internship at "Richmond, Hawkesbury Area" as Sydney, so the two never
# merged. In the NAS store that day 129 rows were filed regional by that
# rule; these 25 names on them are Greater Sydney (about 32 rows, 9 shown).
# NSW must be named because several exist in other states too: Richmond
# (VIC, QLD, TAS), Fairfield (VIC, QLD), Leichhardt (QLD), Newington (VIC),
# Moore Park (QLD). Helensburgh is left out: it is Wollongong's, which is
# regional here.
_SYDNEY_IF_NSW = {
    "austral", "bella vista", "belrose", "camellia", "cecil park",
    "elizabeth bay", "engadine", "erskine park", "fairfield", "harris park",
    "kemps creek", "kurnell", "leichhardt", "marrickville", "millers point",
    "minchinbury", "minto", "moore park", "newington", "oakdale",
    "potts point", "pymble", "richmond", "rooty hill", "rouse hill",
}

_NSW_REGIONAL = {
    "newcastle", "wollongong", "gosford", "central coast", "wyong",
    "maitland", "port macquarie", "coffs harbour", "tamworth", "dubbo",
    "orange", "bathurst", "wagga wagga", "albury", "armidale", "lismore",
    "ballina", "nowra", "goulburn", "queanbeyan", "broken hill", "griffith",
    "shellharbour", "kiama", "singleton", "muswellbrook", "cessnock",
    "tweed heads", "grafton", "taree", "hunter valley", "illawarra",
}

# city -> state
_OTHER_STATE_CITIES = {
    "melbourne": "vic", "geelong": "vic", "ballarat": "vic", "bendigo": "vic",
    "brisbane": "qld", "gold coast": "qld", "sunshine coast": "qld",
    "townsville": "qld", "cairns": "qld", "toowoomba": "qld", "mackay": "qld",
    "rockhampton": "qld", "gladstone": "qld", "ipswich": "qld",
    "perth": "wa", "bunbury": "wa", "fremantle": "wa", "karratha": "wa",
    "port hedland": "wa", "kalgoorlie": "wa",
    "adelaide": "sa", "whyalla": "sa", "mount gambier": "sa",
    "hobart": "tas", "launceston": "tas", "devonport": "tas",
    "darwin": "nt", "alice springs": "nt",
    "canberra": "act",
}

_STATE_NAMES = {
    "new south wales": "nsw", "nsw": "nsw",
    "victoria": "vic", "vic": "vic",
    "queensland": "qld", "qld": "qld",
    "western australia": "wa", "wa": "wa",
    "south australia": "sa", "sa": "sa",
    "tasmania": "tas", "tas": "tas",
    "northern territory": "nt", "nt": "nt",
    "australian capital territory": "act", "act": "act",
}

_NATIONAL_TERMS = {
    "australia", "nationwide", "national", "various locations",
    "multiple locations", "remote", "work from home", "anywhere",
}

#: Location words stripped out of titles ("Engineering Intern - Sydney").
_LOCATION_WORDS = (
    _SYDNEY_METRO | _NSW_REGIONAL | set(_OTHER_STATE_CITIES) | set(_STATE_NAMES)
)


def _longest_first(names) -> list[str]:
    """Longest name first, so "north sydney" is tried before "sydney" -- and
    alphabetical among equals, so the answer does not depend on set order.

    The vocabularies above are sets, and Python randomises string hashing per
    process: sorted by length alone, "Botany, Sydney NSW" came back as the
    city `botany` on one run and `sydney` on the next. Same bucket either
    way, but a stored column should not change with the interpreter's seed.
    """
    return sorted(names, key=lambda name: (-len(name), name))


def _basic_clean(text: str) -> str:
    text = (text or "").lower().strip()
    text = _PUNCT.sub(" ", text)
    return _WS.sub(" ", text).strip()


def normalise_company(company: str) -> str:
    """'ARUP Australia Pty Ltd' / 'Arup Group' / 'Arup' -> 'arup'."""
    text = _BRACKETED.sub(" ", company or "")
    text = _basic_clean(text)
    if not text:
        return ""
    tokens = text.split()
    while len(tokens) > 1 and tokens[-1] in _COMPANY_SUFFIXES:
        tokens.pop()
    if tokens and tokens[0] == "the" and len(tokens) > 1:
        tokens.pop(0)
    name = " ".join(tokens)
    return _COMPANY_ALIASES.get(name, name)


def normalise_title(title: str) -> str:
    """Drop brackets, req numbers, filler and trailing location words."""
    text = _BRACKETED.sub(" ", title or "")
    text = _REQ_NUMBER.sub(" ", text)
    text = _basic_clean(text)
    if not text:
        return ""

    for phrase, short in _TITLE_PHRASES.items():
        text = re.sub(rf"\b{re.escape(phrase)}\b", short, text)

    # Strip multi-word location phrases before tokenising.
    for phrase in _longest_first(_LOCATION_WORDS):
        if " " in phrase and phrase in text:
            text = text.replace(phrase, " ")

    tokens = [
        _TITLE_SYNONYMS.get(t, t)
        for t in text.split()
        if t not in _TITLE_FILLER and t not in _LOCATION_WORDS and len(t) > 1
    ]
    return " ".join(tokens)


def title_tokens(title_norm: str) -> frozenset[str]:
    return frozenset(title_norm.split())


def _states_mentioned(contains) -> set[str]:
    """Every distinct state the text names, by abbreviation or via a city.

    Cities count so that "Perth, Sydney, Brisbane" reads as national the same
    way "WA, NSW, QLD" does -- an employer listing one site per state is
    describing the same thing either way.
    """
    states = {
        _STATE_NAMES[name] for name in _STATE_NAMES if contains(name)
    }
    states |= {
        _OTHER_STATE_CITIES[city] for city in _OTHER_STATE_CITIES if contains(city)
    }
    if any(contains(city) for city in _SYDNEY_METRO | _NSW_REGIONAL):
        states.add("nsw")
    return states


def normalise_location(location: str | None) -> tuple[str, str, str]:
    """Return (city, state, bucket).

    bucket in {sydney_metro, nsw_regional, other_state, national, unknown}.

    Location is deliberately NOT part of the dedup key -- it is the least
    consistently formatted field across sources. Adzuna gives
    ['Australia', 'New South Wales', 'Sydney']; Seek gives 'Sydney CBD, Inner
    West & Eastern Suburbs'; GradConnection often gives nothing. This function
    exists to make those comparable enough for a compatibility CHECK, and to
    drive location scoring.
    """
    text = _basic_clean(location or "")
    if not text:
        return "", "", "unknown"

    def contains(name: str) -> bool:
        return re.search(rf"\b{re.escape(name)}\b", text) is not None

    # Checked before the city loops, because the first-match-wins scan below
    # cannot express "everywhere". Prosple's commonest location is literally
    # "SA, WA, NSW, QLD, VIC", which used to return the first state it
    # recognised -- nsw_regional, scoring 0.60, for a listing that is not in
    # NSW in any meaningful sense. Three states means the employer runs the
    # program nationally, so say so.
    #
    # NSW being one of them does not make it a Sydney role: the NSW placement
    # may be Newcastle, and `national` keeps src/relocation.py applicable,
    # which `sydney_metro` would switch off entirely.
    if len(_states_mentioned(contains)) >= 3:
        return "", "", "national"

    # A state the text NAMES outranks a suburb it merely shares a name with.
    # Adzuna's area array for a Tasmanian job reads "Australia, Tasmania,
    # Central Coast, Ulverstone", and the NSW Central Coast won: a casual job
    # in Ulverstone reached the digest as commutable, with no relocation
    # penalty (2026-11-07). Liverpool, Ryde, Newcastle and Richmond all exist
    # elsewhere too. Only when NSW is not named as well -- "Sydney NSW or
    # Melbourne VIC" still starts in Sydney.
    named = {_STATE_NAMES[name] for name in _STATE_NAMES if contains(name)}
    elsewhere = bool(named) and "nsw" not in named

    if not elsewhere:
        for city in _longest_first(_SYDNEY_METRO):
            if contains(city):
                return city, "nsw", "sydney_metro"

        if "nsw" in named:
            for city in _longest_first(_SYDNEY_IF_NSW):
                if contains(city):
                    return city, "nsw", "sydney_metro"

        for city in _longest_first(_NSW_REGIONAL):
            if contains(city):
                return city, "nsw", "nsw_regional"

    for city in sorted(_OTHER_STATE_CITIES, key=len, reverse=True):
        if contains(city):
            return city, _OTHER_STATE_CITIES[city], "other_state"

    for name in sorted(_STATE_NAMES, key=len, reverse=True):
        if contains(name):
            state = _STATE_NAMES[name]
            return "", state, "nsw_regional" if state == "nsw" else "other_state"

    # After the states, so "Western Australia" is WA and not "Australia".
    if any(contains(term) for term in _NATIONAL_TERMS):
        return "", "", "national"

    return "", "", "unknown"


#: Not in Australia at all. Stored and filed like everything else that fails
#: a gate (src/surfacing.py) -- never deleted.
OFFSHORE = "offshore"

_ISO3_PREFIX = re.compile(r"^\s*([A-Z]{3})\s+-\s")

#: Workday writes locations as "USA - Everett, WA" / "GBR - Bristol, UK", and
#: WA parses as Western Australia -- which put a Boeing internship in
#: Washington State into the digest. Only countries these sources actually
#: post from need to be here.
_OTHER_COUNTRIES = re.compile(
    r"\b(usa|u\.s\.a|united states|america|canada|united kingdom|england|"
    r"scotland|ireland|germany|france|spain|italy|netherlands|poland|sweden|"
    r"norway|finland|denmark|switzerland|austria|czech|india|china|japan|"
    r"korea|singapore|malaysia|indonesia|thailand|vietnam|philippines|"
    r"new zealand|south africa|brazil|mexico|chile|uae|saudi|qatar|turkey)\b",
    re.IGNORECASE,
)
_NAMES_AUSTRALIA = re.compile(r"\baustralia(?:n|sia)?\b|\banz\b|\bapac\b", re.IGNORECASE)

#: "Primary Location VIC - Epping", at the very start of the ad. Anchored on
#: purpose: a bare WA / SA / NT anywhere in prose is noise ("Perth Airport ...
#: NT"), and a looser form of this rule was wrong on 9 of the 11 rows it hit.
_STATED_STATE = re.compile(
    r"^\W*primary location\W+(NSW|VIC|QLD|WA|SA|TAS|ACT|NT)\b\W*([A-Za-z][A-Za-z .'-]{1,40})?",
    re.IGNORECASE,
)


def names_another_country(text: str) -> bool:
    """For a LOCATION string from an ATS. Not for Adzuna's, whose suburb names
    include "Denmark" (WA) and "Canada Bay" (NSW)."""
    text = text or ""
    match = _ISO3_PREFIX.match(text)
    if match and match.group(1).upper() != "AUS":
        return True
    return bool(_OTHER_COUNTRIES.search(text))


def location_override(title: str, company: str, description: str
                      ) -> tuple[str, str, str] | None:
    """(city, state, bucket) when the listing itself contradicts its location.

    A source's location field is sometimes simply wrong, and the listing says
    so. Both cases are live, 2026-09-19:

      * Adzuna resolved "Epping" to Epping NSW for a job whose text opens
        "Primary Location VIC - Epping". It scored 60.3 as `sydney_metro`,
        third in the store, and because dedupe requires compatible buckets
        it could never merge with its correctly-located twin.
      * Prosple's "GHD New Zealand" states no location at all, so it was
        `unknown` and headed the digest's closing section.

    The company test asks for another country AND no mention of Australia:
    "Babcock Australia & New Zealand", "Penske Australia & New Zealand" and
    "Chartered Accountants ANZ" are Australian employers. The country list is
    never run over a location string here, only over who is hiring and what
    the role is called.
    """
    for text in (company or "", title or ""):
        if _OTHER_COUNTRIES.search(text) and not _NAMES_AUSTRALIA.search(text):
            return "", "", OFFSHORE

    stated = _STATED_STATE.match((description or "")[:200])
    if stated:
        state = stated.group(1).upper()
        suburb = (stated.group(2) or "").strip()
        # Through normalise_location, so a stated NSW suburb still resolves to
        # sydney_metro or nsw_regional by the one vocabulary that knows them.
        city, found_state, bucket = normalise_location(f"{suburb}, {state}")
        if found_state and found_state != state.lower():
            # The suburb name is ambiguous and won the scan; the STATE was
            # stated outright, so it is what stands.
            city, found_state, bucket = normalise_location(state)
        if bucket != "unknown":
            return city, found_state, bucket
    return None


def resolve_location(location: str | None, *, title: str = "", company: str = "",
                     description: str = "") -> tuple[str, str, str]:
    """normalise_location, then let the listing overrule a wrong answer."""
    base = normalise_location(location)
    override = location_override(title, company, description)
    if override is None:
        return base
    if override[2] == OFFSHORE:
        # Only when the source gave no usable location of its own. A legal
        # entity name is not a workplace: "TeamViewer Germany GmbH" hires in
        # Adelaide and "Barminco USA" recruits from Perth, and both arrive
        # with an Australian location that should be believed.
        return override if base[2] == "unknown" else base
    # A stated state only overrules a DIFFERENT state; agreeing with the
    # source's own, more specific answer must not blur it.
    if override[1] and override[1] != base[1]:
        return override
    return base


def locations_compatible(a_bucket: str, b_bucket: str) -> bool:
    """Used as a dedup guard, not a key. Unknown is compatible with anything."""
    if "unknown" in (a_bucket, b_bucket) or "national" in (a_bucket, b_bucket):
        return True
    return a_bucket == b_bucket
