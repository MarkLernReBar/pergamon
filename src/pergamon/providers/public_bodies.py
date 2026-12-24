"""Public bodies in the United States and their web domains.

- ``census-government-units``: the yearly Census Bureau list of counties, cities, townships,
  special districts, school districts and public pension systems. One file, no phone or email.
- ``dotgov-domains``: the daily list of registered .gov domains. The security contact column
  exists for vulnerability reports, so it is dropped while the file is read.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import unicodedata
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime
from difflib import get_close_matches
from itertools import pairwise
from typing import Literal, NamedTuple
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError
from xml.parsers import expat

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, read_file

_CENSUS = "census-government-units"
_CENSUS_HOST = "www2.census.gov"
_CENSUS_URL = f"https://{_CENSUS_HOST}/programs-surveys/gus/datasets/2026/gov_units_2026.zip"
# From the documentation inside the 2026 file. Change these lines when the year in the URL changes.
_CENSUS_PERIOD = "Units active in the fiscal year that ended 2026-06-30, extracted on 2026-08-13"
_CENSUS_TTL = 604_800.0
_CENSUS_MAX_BYTES = 60_000_000
_MAX_UNZIPPED = 300_000_000

_DOTGOV = "dotgov-domains"
_DOTGOV_HOST = "raw.githubusercontent.com"
_DOTGOV_URL = f"https://{_DOTGOV_HOST}/cisagov/dotgov-data/main/current-full.csv"
_DOTGOV_PAGE = "https://github.com/cisagov/dotgov-data/blob/main/current-full.csv"
_DOTGOV_TTL = 21_600
_DOTGOV_MAX_BYTES = 30_000_000

_STATE_FIPS = {
    code: state
    for state, code in (
        pair.split(":")
        for pair in (
            "AL:01 AK:02 AZ:04 AR:05 CA:06 CO:08 CT:09 DE:10 DC:11 FL:12 GA:13 HI:15 ID:16 IL:17 "
            "IN:18 IA:19 KS:20 KY:21 LA:22 ME:23 MD:24 MA:25 MI:26 MN:27 MS:28 MO:29 MT:30 NE:31 "
            "NV:32 NH:33 NJ:34 NM:35 NY:36 NC:37 ND:38 OH:39 OK:40 OR:41 PA:42 RI:44 SC:45 SD:46 "
            "TN:47 TX:48 UT:49 VT:50 VA:51 WA:53 WV:54 WI:55 WY:56 AS:60 GU:66 MP:69 PR:72 VI:78"
        ).split()
    )
}
_STATES = frozenset(_STATE_FIPS.values())
_STATE_NAMES = {code: name for name, code in US_STATES.items()}

# The source shortens many names. Each short form also answers to its full words.
_SHORT_FORMS = {
    short: tuple(full.split())
    for short, full in (
        pair.split("=")
        for pair in (
            "acad=academy,admin=administrative,assn=association,assoc=association,auth=authority,"
            "bd=board,ben=benefit,bor=borough,boro=borough,cc=community college,"
            "cdd=community development district,cent=central,cmnty=community,cmty=community,"
            "cntr=center,cntrl=central,cnty=county,co=county,comm=community,cons=consolidated,"
            "conserv=conservation,consol=consolidated,corp=corporation,ctl=central,ctr=center,"
            "ctrl=central,cty=county,dept=department,dev=development,dist=district,dst=district,"
            "e=east,ed=education,educ=education,elem=elementary,emp=employee,empl=employee,"
            "fpd=fire protection district,frs=florida retirement system,ft=fort,govt=government,"
            "hgts=heights,hlth=health,hosp=hospital,hts=heights,impr=improvement,"
            "improv=improvement,ind=independent,indep=independent,isd=independent school district,"
            "jt=joint,lib=library,lk=lake,metro=metropolitan,mgmt=management,mt=mount,mtn=mountain,"
            "mud=municipal utility district,mun=municipal,muni=municipal,n=north,nyc=new york city,"
            "nys=new york state,pera=public employees retirement association,"
            "pers=public employees retirement system,prot=protection,protec=protection,pub=public,"
            "pud=public utility district,rec=recreation,redev=redevelopment,reg=regional,"
            "ret=retirement,rfpd=rural fire protection district,s=south,sch=school,schl=school,"
            "sd=school district,sep=separate,serv=service,spec=special,spgs=springs,spl=special,"
            "st=saint,strs=state teachers retirement system,svc=service,"
            "swcd=soil water conservation district,sys=system,"
            "tdd=transportation development district,tech=technical,trans=transportation,"
            "trs=teachers retirement system,twn=town,twp=township,univ=university,"
            "usd=unified school district,util=utility,vil=village,vill=village,vlg=village,"
            "voc=vocational,w=west,wcid=water control improvement district,wtr=water"
        ).split(",")
    )
}
_FILLER = frozenset(("of", "the", "and"))
# Words for a kind of body. Singular and plural mean the same thing in these.
_KIND_WORDS = frozenset(
    (
        "authority cemetery college department employee fireman hospital library park pension "
        "policeman school service sewer system teacher utility"
    ).split()
)


def _plain(text: str) -> str:
    """Lower case without accents or apostrophes."""
    if not text.isascii():
        text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return text.lower().replace("'", "").replace("`", "")


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _plain(text))


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    return word[:-1] if len(word) > 3 and word[-1] == "s" and word[-2] != "s" else word


def _strict(word: str) -> str:
    """Keep Kings apart from King, while schools still equals school."""
    single = _singular(word)
    return single if single in _KIND_WORDS else word


def _full_words(word: str) -> tuple[str, ...]:
    return _SHORT_FORMS.get(word) or _SHORT_FORMS.get(_singular(word), ())


def _search_text(
    *parts: str | None, extra: Iterable[str] = (), fold: Callable[[str], str] = _singular
) -> str:
    """Whole words with spaces around them, the full words behind each short form, and each pair
    of neighbors as one word, so DeKalb finds DE KALB."""
    words = _words(" ".join(p for p in parts if p))
    found = {fold(each) for word in words for each in (word, *_full_words(word))}
    found |= {fold(word) for word in extra}
    found |= {fold(first + second) for first, second in pairwise(words)}
    # Spaced initials are one word, so N Y C is found as New York City.
    for run in re.findall(r"\b[a-z](?: [a-z])+\b", " ".join(words)):
        found |= {fold(each) for each in (run.replace(" ", ""), *_full_words(run.replace(" ", "")))}
    return f" {' '.join(sorted(found))} "


# Words that people add to the name of a school system or a pension plan, and that the published
# name often lacks or replaces with another one.
_SPARE_WORDS = (
    (frozenset("school schools sch schs isd".split()), frozenset("public system district".split())),
    (
        frozenset("retirement pension".split()),
        frozenset("system fund plan association".split()),
    ),
)


def _query_words(query: str) -> list[str]:
    words = [word for word in _words(query) if word not in _FILLER]
    for kind, spare in _SPARE_WORDS:
        if not kind.isdisjoint(words):
            words = [word for word in words if word not in spare]
    return words


def _matcher(
    query: str, fold: Callable[[str], str] = _singular, *, all_words: bool = False
) -> Callable[[str], bool]:
    words = [word for word in _words(query) if word not in _FILLER]
    words = words if all_words else _query_words(query)
    needs: list[tuple[list[str], list[str]]] = []
    for at, word in enumerate(words):
        joined = ("".join(words[at : at + 2]), "".join(words[max(at - 1, 0) : at + 1]))
        one = dict.fromkeys(f" {fold(each)} " for each in (word, *joined))
        needs.append((list(one), [f" {fold(each)} " for each in _full_words(word)]))

    def fits(text: str, one: list[str], full: list[str]) -> bool:
        return any([each in text for each in one]) or (
            bool(full) and all([each in text for each in full])
        )

    def matches(text: str) -> bool:
        for one, full in needs:
            if not fits(text, one, full):
                return False
        return True

    return matches


def _place_key(name: str) -> str:
    """Compare places without spaces, so De Kalb finds DEKALB and St. Louis finds SAINT LOUIS."""
    words = _words(name)
    if words and words[0] in ("st", "ft", "mt"):
        words[0] = _SHORT_FORMS[words[0]][0]
    return "".join(words)


def _county_key(name: str) -> str:
    plain = " ".join(_words(name))
    plain = re.sub(
        r" (city and borough|city and county|census area|municipality|county|parish|borough)$",
        "",
        plain,
    )
    key = _place_key(plain)
    return "washingtondc" if key == "districtofcolumbia" else key


def _check_state(value: str | None) -> str | None:
    if value is None:
        return None
    if value.upper() not in _STATES:
        raise ValueError("Use a two-letter US state code, such as TX")
    return value.upper()


def _split_state(query: str | None, state: str | None) -> tuple[str | None, str | None]:
    """Read "New York, NY" and "Austin, Texas" as a name and a state."""
    name, comma, last = (query or "").rpartition(",")
    code = last.strip().upper()
    code = US_STATES.get(" ".join(code.lower().split()), code)
    if state in (None, code) and comma and _query_words(name) and code in _STATES:
        return name.strip(), code
    return query, state


def _check_words(value: str | None) -> str | None:
    if value is not None and not _query_words(value):
        raise ValueError("Put at least one word from the name in query")
    return value


def _page(offset: int, count: int, total: int) -> Page:
    end = offset + count
    return Page(total=total, next_cursor=str(end) if count and end < total else None)


# ---------------------------------------------------------------------------
# Census Bureau list of governments
# ---------------------------------------------------------------------------

UnitType = Literal[
    "county",
    "municipality",
    "township",
    "special_district",
    "school_district",
    "dependent_school_district",
    "pension_system",
]
_GENERAL: tuple[UnitType, ...] = ("county", "municipality", "township")
_SCHOOLS: tuple[UnitType, ...] = ("school_district", "dependent_school_district")
_INDUSTRY: dict[UnitType, str] = {
    "county": "County government",
    "municipality": "City or town government",
    "township": "Township or town government",
    "special_district": "Special district",
    "school_district": "School district",
    "dependent_school_district": "School system run by a county, city or state",
    "pension_system": "Public pension system",
}
_SHEETS: dict[str, UnitType | None] = {
    "General Purpose": None,
    "Special District": "special_district",
    "School District": "school_district",
    "DEP School Dist": "dependent_school_district",
    "Public Pension Sys": "pension_system",
}
_GENERAL_CODES: dict[str, UnitType] = {"1": "county", "2": "municipality", "3": "township"}
_PARENT_LEVELS = {
    "0": "state",
    **_GENERAL_CODES,
    "4": "special_district",
    "5": "school_district",
}

Function = Literal[
    "airport",
    "cemetery",
    "commercial",
    "corrections",
    "drainage",
    "education",
    "electric_power",
    "fire",
    "flood_control",
    "health",
    "highway",
    "hospital",
    "housing",
    "industrial_development",
    "irrigation",
    "library",
    "mortgage_credit",
    "multi_function",
    "natural_gas",
    "natural_resources",
    "other_single_function",
    "parking",
    "parks",
    "police",
    "port",
    "reclamation",
    "sewer",
    "soil_conservation",
    "solid_waste",
    "transit",
    "water",
    "welfare",
]
# Publisher function codes behind each plain word. A combined code sits under both of its services.
_FUNCTIONS: dict[Function, tuple[str, ...]] = {
    "airport": ("01",),
    "cemetery": ("02",),
    "commercial": ("03",),
    "corrections": ("04", "05"),
    "drainage": ("51",),
    "education": ("09",),
    "electric_power": ("92",),
    "fire": ("24", "96"),
    "flood_control": ("63",),
    "health": ("32",),
    "highway": ("44", "45"),
    "hospital": ("40",),
    "housing": ("50",),
    "industrial_development": ("41",),
    "irrigation": ("64",),
    "library": ("52",),
    "mortgage_credit": ("42",),
    "multi_function": ("99",),
    "natural_gas": ("93",),
    "natural_resources": ("59", "97"),
    "other_single_function": ("89",),
    "parking": ("60",),
    "parks": ("61",),
    "police": ("62",),
    "port": ("87",),
    "reclamation": ("86",),
    "sewer": ("80", "98"),
    "soil_conservation": ("88",),
    "solid_waste": ("81",),
    "transit": ("94",),
    "water": ("91", "96", "97", "98"),
    "welfare": ("77", "79"),
}


class UnitSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the name of the public body, in any order, such as Travis County or Houston "
            "school district. Every word must match. Put the state in state, not here."
        ),
    )
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Two-letter code of the state the body belongs to, such as TX.",
    )
    unit_type: UnitType | None = Field(
        default=None,
        description=(
            "Kind of public body. Cities, villages and boroughs are municipality, and so is a "
            "merged city and county such as Philadelphia. Towns in New England, New York and "
            "Wisconsin are township. School systems run by a county, city or state are "
            "dependent_school_district, as in most of Maryland, North Carolina and Virginia. "
            "For all school systems with students in a state, leave this out and set "
            "min_enrollment to 1."
        ),
    )
    function: Function | None = Field(
        default=None,
        description=(
            "What a special district does, such as water, fire or library. Returns special "
            "districts only. Most districts with several services are under multi_function. A "
            "district for water and fire, sewers or natural resources is under both services."
        ),
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "County the body mainly serves, such as Travis. Add state, because many states share "
            "county names. Write Baltimore City for an independent city. Connecticut has planning "
            "regions here, such as Capitol, and New York City is one county."
        ),
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="City in the mailing address, such as Austin. Not the area the body serves.",
    )
    min_population: int | None = Field(
        default=None,
        ge=0,
        le=100_000_000,
        description="Smallest population. Only counties, municipalities and townships have one.",
    )
    max_population: int | None = Field(
        default=None, ge=0, le=100_000_000, description="Largest population."
    )
    min_enrollment: int | None = Field(
        default=None,
        ge=0,
        le=10_000_000,
        description="Fewest students. Only school districts and college districts have a count.",
    )
    max_enrollment: int | None = Field(
        default=None, ge=0, le=10_000_000, description="Most students."
    )
    active_only: bool = Field(
        default=True,
        description="Leave out dormant bodies, which exist on paper with no financial activity.",
    )
    sort: Literal["population", "enrollment", "name"] = Field(
        default="population",
        description=(
            "population and enrollment put the largest first and bodies without a count last. "
            "With query, the default puts the closest names first and then the largest. name is "
            "alphabetical."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(
        default=0, ge=0, le=200_000, description="Rows to skip. Use next_cursor for the next page."
    )

    _state = field_validator("state")(_check_state)
    _query = field_validator("query")(_check_words)

    @property
    def wants_population(self) -> bool:
        return self.min_population is not None or self.max_population is not None

    @property
    def wants_enrollment(self) -> bool:
        return self.min_enrollment is not None or self.max_enrollment is not None

    @model_validator(mode="after")
    def check_scope(self) -> UnitSearch:
        self.query, self.state = _split_state(self.query, self.state)
        if not (
            any((self.query, self.state, self.unit_type, self.function, self.county, self.city))
            or self.wants_population
            or self.wants_enrollment
        ):
            raise ValueError(
                "Narrow the search with a name, state, county, city, unit_type, function, "
                "population or enrollment"
            )
        for low, high, what in (
            (self.min_population, self.max_population, "population"),
            (self.min_enrollment, self.max_enrollment, "enrollment"),
        ):
            if low is not None and high is not None and low > high:
                raise ValueError(f"min_{what} is larger than max_{what}")
        if self.function and self.unit_type not in (None, "special_district"):
            raise ValueError("function applies to special districts only")
        if self.wants_population and self.wants_enrollment:
            raise ValueError("No public body has both a population and an enrollment in this file")
        if self.wants_population and (self.function or self.unit_type not in (None, *_GENERAL)):
            raise ValueError("Only a county, municipality or township has a population here")
        if self.wants_enrollment and (self.function or self.unit_type not in (None, *_SCHOOLS)):
            raise ValueError("Only school districts have an enrollment here")
        return self


class _Unit(NamedTuple):
    id: str
    name: str
    known_as: str
    extra_words: tuple[str, ...]
    text: str
    unit_type: UnitType
    sheet: str
    form: str | None
    function: str | None
    level: str | None
    title: str | None
    title_withheld: bool
    has_staff: bool
    address: str
    box: str
    name_cut: bool
    city: str | None
    mail_state: str | None
    zip: str | None
    zip4: str | None
    state: str | None
    state_fips: str
    county_fips: str | None
    place_fips: str | None
    county: str | None
    website: str | None
    host: str | None
    web_page: str
    web_fault: str | None
    population: int | None
    population_year: int | None
    enrollment: int | None
    enrollment_year: int | None
    active: bool
    parent_id: str | None
    parent_name: str | None
    parent_level: str | None


class _Units(NamedTuple):
    units: list[_Unit]
    owners: dict[str, str]
    sharing: dict[str, int]
    modified: str | None
    read_on: str


# Some entries in the title column name a person or a law firm. Only plain office titles pass.
_OFFICE_WORDS = frozenset(
    (
        "account accountant accounting accounts acct acting adm admin administration "
        "administrative administrator adminstration adminstrative adminstrator affairs agent "
        "analyst assessor assist assistant associate asst attorney attorneys atty auditor bd "
        "benefits billing board book bookeeper bookkeeper budget bus business cao ceo cfo chair "
        "chairman chairperson chairwoman chancellor chancery cheif chief clerk clk collector comm "
        "commission commissioner commissioners committee communications comptroller "
        "conservationist consultant controller coord coordinator council counsel cpa deputy dir "
        "director directors employee enforcement engineer ex exec executive fin finance financial "
        "fiscal gis head hr inspector interim internal judge judges keeper law lawyer legal "
        "librarian manager managers managing mayor member mgmt mgr office officer offices official "
        "operations operator paralegal payable payroll person personnel planner planning pres "
        "president presiding prin principal purchasing recorder recording records registered "
        "registrar reporting representative sec secretary sect secty secy select selectboard "
        "selectman selectmen selectwoman senior sexton sheriff solicitor specialist sr staff sup "
        "superintendant superintendent superintendents supervisor supervisors support supt supv "
        "tax technician treas treasure treasurer treasurers treasury tres tresurer trustee "
        "trustees vice volunteer vp warden zoning"
    ).split()
)
# Fine beside an office word, but no title on their own.
_OTHER_TITLE_WORDS = frozenset(
    (
        "a airport and area at authority boro borough building cemetery city code community "
        "conservation county court department dept dev development dist district districts div "
        "division drainage economic ed education emergency ems fire first for fund gen general "
        "grants health highway hospital housing human ii iii in information jury library "
        "management municipal of on operating or parish park parks pension plan police port "
        "program project projects property protection public recreation regional relations relief "
        "research resource resources retirement risk road roads s safety sanitary sch school "
        "schools schs service services sewer soil solid special state system systems tech "
        "technology the to town township transportation twp unit util utilities utility village "
        "waste water watershed works"
    ).split()
)
_ENDINGS = frozenset(
    "org com net gov edu mil info biz school live online travel energy health education site app "
    "church community library fire agency".split()
)


def _office_title(raw: str | None, own_words: frozenset[str]) -> tuple[str | None, bool]:
    if raw is None:
        return None, False
    joined = re.sub(r"\b(?:[A-Z] )+[A-Z]\b", lambda m: m[0].replace(" ", ""), raw)
    words = _words(joined.replace("'S", ""))
    if ("human resources" in " ".join(words) or any(w in _OFFICE_WORDS for w in words)) and all(
        w in _OFFICE_WORDS or w in _OTHER_TITLE_WORDS or w in own_words or w.isdigit()
        for w in words
    ):
        return raw, False
    return None, True


# An address line can name a person, and a small body often lists an officer's home. A line passes
# when each word is known here or is the name of a street behind a house number.
_STREET_WORDS = frozenset(
    (
        "st street streets ave av aven avenue avenues rd road dr drive ln lane ct court cir circle "
        "pl place blvd boulevard way pkwy pky parkway hwy highway sq square ter terr terrace trl "
        "trail pike plz plaza loop lp rte route rt xing crossing expy expressway tpke tpk turnpike "
        "cv cove bnd bend run aly alley pt point row path hl hill hls hills hts heights rdg ridge "
        "ctr center centre fwy freeway mall br crk creek vw view pass brg park spur grv ext "
        "extension cswy causeway jct walk lndg holw speedway mile isle commons broadway "
        "mnr manor mdws gdns grn green trce trace trfy vlg str strs hwys"
    ).split()
)
_UNIT_WORDS = frozenset(
    (
        "ste suite rm room rooms fl floor flr bldg building unit ofc office offices apt apartment "
        "lot trlr lbby lobby frnt rear side bsmt basement uppr lowr dept department stop drop pmb "
        "wing tower annex hall courthouse house complex"
    ).split()
)
_DIRECTIONS = frozenset(
    "n s e w ne nw se sw north south east west northeast northwest southeast southwest".split()
)
_OTHER_ADDRESS_WORDS = (
    _OFFICE_WORDS
    | _OTHER_TITLE_WORDS
    | frozenset(
        (
            "bld bus business byp bypass civic delivery eight eighth fifth first five four fourth "
            "government hcr lower mail nine ninth no number old one rfd rural second seven seventh "
            "six sixth station ten tenth third three top two upper"
        ).split()
    )
)
_BOX = re.compile(
    r"\bP\W*O\W*(?:B[OXC]+|DRAWER|CALLER)\b(?:\W*NO\b)?[\W_]*[\w-]*"
    r"|\bP\W*O\W*B?(?:OX)?\W*\d[\w-]*|^(?:BOX|DRAWER)\W+[\w-]+|\bGENERAL DELIVERY\b"
)
_NAMED_STREETS = frozenset("avenida calle camino paseo rue via".split())
# Classes of words: n number, d direction, u unit, s street, a street word that comes first,
# b box, k other known word, x unknown word. An unknown word is safe only as a street name.
_SAFE_LINE = re.compile(r"[^x]*|(?:u[nk])*d?n(?:[^b]{0,8}s|[dn]*x|[dk]*a[^nb]{0,5})[^x]*")
_LINE_START = re.compile(r"[NSEW#]*\d|^(?:ONE|TWO)\b|\b(?:P\W?O\b|BOX|STE|SUITE|RM|ROOM|UNIT|FL)\b")
_HOME_ADDRESS = re.compile(r"\b(?:APT|APARTMENT|TRLR|LOT)\b")

_WORD_CLASS = {
    **dict.fromkeys(_OTHER_ADDRESS_WORDS, "k"),
    **dict.fromkeys(("box", "drawer", "pob"), "b"),
    **dict.fromkeys(_NAMED_STREETS, "a"),
    **dict.fromkeys(_STREET_WORDS, "s"),
    **dict.fromkeys((*_UNIT_WORDS, *"abcdefghijklmnopqrstuvwxyz"), "u"),
    **dict.fromkeys(_DIRECTIONS, "d"),
    **dict.fromkeys(("one", "two"), "n"),
}


def _word_classes(text: str, own_words: frozenset[str]) -> str:
    found = ""
    for word in _words(text):
        if kind := _WORD_CLASS.get(word):
            found += kind
        elif not word.isalpha():
            found += "n"
        else:
            found += "k" if len(word) == 2 or word in own_words else "x"
    return found


def _address(lines: Sequence[str], own_words: frozenset[str]) -> tuple[str, str, bool]:
    """Return the safe address, its post office boxes and whether a name may have been cut."""
    safe: list[str] = []
    boxes: list[str] = []
    doubtful = False
    for raw in lines:
        line = re.split(r"\bATTN\b|\bC/O\b|%", raw)[0]
        box = " ".join(found[0].split()) if (found := _BOX.search(line)) else ""
        kinds = _word_classes(line, own_words)
        if line != raw or "x" in kinds:
            start = _LINE_START.search(line)
            before = line[: start.start()] if start else line
            if "x" in _word_classes(before, own_words):
                doubtful, line = True, line[len(before) :]
                kinds = _word_classes(line, own_words)
        lost = doubtful and not safe and not set(kinds) & set("sxa")
        if not _SAFE_LINE.fullmatch(kinds):
            doubtful, line = True, box
        elif lost or not set(kinds) & set("nub"):
            line = box
        if line := " ".join(line.split()).strip(" ,;:-/.("):
            safe.append(line)
        boxes += [box] if box else []
    return " ".join(safe), " ".join(boxes), doubtful


# Officers of small bodies are often volunteers who list a home. These titles belong to staff,
# who work from an office.
_STAFF_WORDS = frozenset(
    (
        "accountant accounting administration administrative administrator ceo cfo comptroller "
        "controller coo coordinator director engineer exec executive finance hr librarian manager "
        "mgr office payroll staff superintendent supt"
    ).split()
)
# Road and lake districts are often run from a home, even by a paid manager.
_HOME_RUN_FUNCTIONS = frozenset(("44", "59"))
# From this many people or students up, a body has an office. A township can still have none.
_STAFFED_SIZE: dict[UnitType, int] = {
    "county": 1_500,
    "municipality": 1_500,
    "township": 5_000,
    "school_district": 100,
    "dependent_school_district": 100,
}


# A comment in the column, such as "x.com also www.y.org", loses its spaces before it is published.
_TWO_SITES = re.compile(r"\.(?:com|org|net|www|also|and|or)\.(?!us$|(?:[a-z-]+\.)*k-?12\.)")


def _web(raw: str | None) -> tuple[str | None, str | None, str, str | None]:
    """Return a clean address, its host, the page after the host and what is wrong with it."""
    if raw is None:
        return None, None, "", None
    if "@" in raw:
        return None, None, "", "The file holds an email address here, so it is left out."
    try:
        parts = urlsplit(raw if re.match(r"(?i)https?://", raw) else f"http://{raw}")
        name = (parts.hostname or "").rstrip(".")
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        name = port = ""
    ending = name.rsplit(".", 1)[-1]
    if (
        not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}", name)
        or not (len(ending) == 2 or ending in _ENDINGS)
        or re.search(r"\bhttps?\b", name)
        or name.startswith("www.")
        and name.count(".") == 1
        or _TWO_SITES.search(name)
    ):
        return None, None, "", f"The file's entry does not read as a web address: {raw[:200]}"
    if "/~" in parts.path:
        fault = "The file lists a page in a user account on another site, so it is left out."
        return None, None, "", fault
    page = parts.path + (f"?{parts.query}" if parts.query else "")
    url = f"{parts.scheme.lower()}://{name}{port}{page}"
    url += f"#{parts.fragment}" if parts.fragment else ""
    plain_page = re.sub(r"(?i)^/(index|default|home)?(\.\w{3,5})?/?$", "", page)
    return url, re.sub(r"^www\d?\.", "", name), plain_page, None


# The state, kind and place name of each county, city and township.
_Governed = set[tuple[str | None, UnitType, str]]

_FORM_WORDS = frozenset(
    (
        "borough charter city consolidated county government municipality parish town township "
        "unified village"
    ).split()
)


def _place_words(name: str) -> list[str]:
    """The words of a government's name without its form, so CITY OF DE KALB gives de and kalb."""
    return [w for w in _words(name) if w not in _FORM_WORDS and w not in _FILLER]


# Parts of a web address that say no more than "a government here".
_PLAIN_HOST_WORDS = "|".join(
    sorted(
        {name.replace(" ", "") for name in US_STATES}
        | {code.lower() for code in US_STATES.values()}
        | set(
            (
                "boro borough boroughof ci city cityof co com county countyof gov government govt "
                "info my net online org parish site the town townof township twp us usa vil "
                "village villageof web"
            ).split()
        ),
        key=len,
        reverse=True,
    )
)
_ONLY_PLAIN = re.compile(f"(?:{_PLAIN_HOST_WORDS})*")
_STATE_SITE = re.compile(
    rf"(?:.+\.)?state\.[a-z]{{2}}\.(?:us|gov)|(?:{_PLAIN_HOST_WORDS})\.(?:gov|us)"
)
_SCHOOL_SITE = re.compile(r"(?:^|\.)k-?12\.|\.edu$")
# The site of a library, school or fire department does not stand for its city.
_OTHER_SITE = re.compile(r"library|school|fire|police(?!jury)")
_COUNTY_SITE = re.compile(r"(?:^|\.)co\.|county|parish")
_CITY_SITE = re.compile(r"(?:^|\.)(?:ci|city)\.|cityof")
_TOWNSHIP_SITE = re.compile(r"twp|township")
_TOWN_SITE = re.compile(r"(?:^|\.)(?:town|vil|village)\.|(?:town|village|borough)of")


def _names_body(unit: _Unit, label: str) -> bool:
    """Say whether the web address holds a word of the name or three initials in a row."""
    places = _place_words(unit.name)
    whole = "".join(places)
    if (len(whole) > 2 and whole in label) or any(len(w) > 3 and w in label for w in places):
        return True
    initials = "".join(w[0] for w in _words(unit.name) if w not in _FILLER)
    runs = (initials[at : at + 3] for at in range(len(initials) - 2))
    return any(run in label for run in runs if not run.isdigit())


def _only_names(label: str, name: str) -> bool:
    before, found, after = label.partition(name)
    return bool(found and _ONLY_PLAIN.fullmatch(before) and _ONLY_PLAIN.fullmatch(after))


def _government_site(unit: _Unit, label: str, governed: _Governed) -> bool:
    host = unit.host or ""
    if any(kind not in _plain(unit.name) for kind in _OTHER_SITE.findall(label)):
        return False
    town = _CITY_SITE.search(host) or _TOWNSHIP_SITE.search(host) or _TOWN_SITE.search(host)
    words = _place_words(unit.name)
    core = "".join(words)
    if unit.unit_type == "county":
        if town:
            return False
    elif _COUNTY_SITE.search(host) and not town:
        return False
    # A city and a township often share a name, and the address says which one it is.
    if unit.unit_type == "township" and _CITY_SITE.search(host):
        return (unit.state, "municipality", core) not in governed
    if unit.unit_type == "municipality" and _TOWNSHIP_SITE.search(host):
        return (unit.state, "township", core) not in governed
    short = {words[0][:size] for size in range(3, len(words[0]))} if words else set()
    if len(words) > 1:
        initials = "".join(w[0] for w in words)
        short |= {initials, f"{initials}c"}
    return _names_body(unit, label) or any(_only_names(label, each) for each in short)


def _may_own(unit: _Unit, governed: _Governed) -> bool:
    """Say whether the only or first body that lists a site is likely to run it."""
    host = unit.host or ""
    label = re.sub(r"[^a-z0-9]", "", host.rpartition(".")[0])
    if _STATE_SITE.fullmatch(host) or re.search(r"chamber(?!s)", host):
        return False
    if unit.unit_type in _GENERAL:
        return _government_site(unit, label, governed)
    if unit.web_page:
        return False
    school_site = bool(_SCHOOL_SITE.search(host))
    if unit.unit_type in _SCHOOLS and school_site:
        return True
    if unit.unit_type not in _SCHOOLS and (school_site or "schools" in label):
        return False
    # The housing authority of a city often lists the city's own site.
    words = _words(unit.name)
    runs = {"".join(words[a:b]) for a in range(len(words)) for b in range(a + 1, a + 5)}
    places = [r for r in runs if any((unit.state, kind, r) in governed for kind in _GENERAL)]
    return _names_body(unit, label) and not any(_only_names(label, each) for each in places)


def _own_hosts(units: Sequence[_Unit]) -> tuple[dict[str, str], dict[str, int]]:
    """Say which unit a website belongs to. Many units list a parent, manager or directory page."""
    by_host: dict[str, list[_Unit]] = defaultdict(list)
    for unit in units:
        if unit.host:
            by_host[unit.host].append(unit)
    governed = {
        (u.state, u.unit_type, "".join(_place_words(u.name)))
        for u in units
        if u.unit_type in _GENERAL
    }
    owners: dict[str, str] = {}
    for host, users in by_host.items():
        owner = users[0] if len(users) == 1 else None
        general = [u for u in users if u.unit_type in _GENERAL]
        for level in _GENERAL if len(users) > 1 else ():
            here = [u for u in general if u.unit_type == level and not u.web_page]
            if here:
                if len(here) == 1 and (level != "township" or len(general) == 1):
                    owner = here[0]
                break
        if owner and _may_own(owner, governed):
            owners[host] = owner.id
    return owners, {host: len(users) for host, users in by_host.items() if len(users) > 1}


def _number(value: str | None) -> int | None:
    digits = (value or "").replace(",", "")
    return int(digits) if digits.isdigit() else None


def _code_and_label(value: str | None) -> tuple[str, str]:
    code, _, label = (value or "").partition(" - ")
    return code.strip(), label.strip()


def _padded(value: str | None, width: int) -> str | None:
    """Restore leading zeros that a numeric cell loses."""
    return value.zfill(width) if value and value.isdigit() else value


def _xml_events(
    data: bytes,
    start: Callable[[str, dict[str, str]], None],
    end: Callable[[str], None],
    text: Callable[[str], None],
) -> None:
    def refuse(*_: object) -> None:
        raise UpstreamError(f"{_CENSUS} file holds an XML document type, which is not read")

    parser = expat.ParserCreate()
    parser.buffer_text = True
    parser.StartDoctypeDeclHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = text
    parser.Parse(data, True)


def _shared_strings(data: bytes) -> list[str]:
    strings: list[str] = []
    parts: list[str] = []
    in_text = False

    def start(tag: str, _: dict[str, str]) -> None:
        nonlocal in_text
        if tag == "si":
            parts.clear()
        in_text = tag == "t"

    def end(tag: str) -> None:
        nonlocal in_text
        in_text = False
        if tag == "si":
            strings.append("".join(parts).strip())

    def text(value: str) -> None:
        if in_text:
            parts.append(value)

    _xml_events(data, start, end, text)
    return strings


def _sheet_rows(data: bytes, strings: list[str], use: Callable[[dict[str, str]], None]) -> None:
    """Hand each row to ``use`` as column letter to text. Blank cells are absent."""
    row: dict[str, str] = {}
    parts: list[str] = []
    column = ""
    shared = False

    def start(tag: str, attributes: dict[str, str]) -> None:
        nonlocal column, shared, row
        if tag == "c":
            parts.clear()
            column = attributes.get("r", "").rstrip("0123456789")
            shared = attributes.get("t") == "s"
        elif tag == "row":
            row = {}

    def end(tag: str) -> None:
        if tag == "c":
            value = "".join(parts)
            if value := strings[int(value)] if shared and value else value.strip():
                row[column] = value
            parts.clear()
        elif tag == "row" and row:
            use(row)

    _xml_events(data, start, end, parts.append)


def _sheet_paths(book: zipfile.ZipFile) -> dict[str, str]:
    relation = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
    targets = {
        str(each.get("Id")): str(each.get("Target"))
        for each in fromstring(book.read("xl/_rels/workbook.xml.rels"))
    }
    found: dict[str, str] = {}
    for sheet in fromstring(book.read("xl/workbook.xml")).iter():
        target = targets.get(str(sheet.get(relation)))
        if sheet.tag.endswith("}sheet") and target:
            path = target.lstrip("/")
            found[str(sheet.get("name")).strip()] = path if path.startswith("xl/") else f"xl/{path}"
    return found


_COMMON_COLUMNS = (
    "CENSUS_ID_PID6",
    "UNIT_NAME",
    "UNIT_TYPE",
    "TITLE",
    "ADDRESS1",
    "ADDRESS2",
    "CITY",
    "STATE",
    "ZIP",
    "ZIP4",
    "WEB_ADDRESS",
    "FIPS_STATE",
    "FIPS_COUNTY",
    "COUNTY_AREA_NAME",
    "ACTIVE",
)
_EXTRA_COLUMNS: dict[str, tuple[str, ...]] = {
    "General Purpose": (
        "POLITICAL_CODE_DESCRIPTION",
        "POPULATION",
        "POPULATION_SOURCE_YEAR",
        "FIPS_PLACE",
    ),
    "Special District": ("FUNCTION_NAME",),
    "School District": ("SCHOOL_ENROLLMENT", "ENROLLMENT_YEAR", "SCHOOL_LEVEL_DESCRIPTION"),
    "DEP School Dist": (
        "SCHOOL_ENROLLMENT",
        "ENROLLMENT_YEAR",
        "SCHOOL_LEVEL_DESCRIPTION",
        "PARENT_CENSUS_ID_PID6",
        "PARENT_UNIT_NAME",
    ),
    "Public Pension Sys": ("PARENT_CENSUS_ID_PID6", "PARENT_UNIT_NAME"),
}


# CALPERS, KPERS and PERSI are one state's letters around the short form for its public employees.
_STATE_PERS = re.compile(r"[a-z]{0,3}pers[a-z]?")
_PLAIN_CITY = re.compile(r"(?:CITY|TOWN|VILLAGE|BOROUGH) OF ")


def _known_as(
    name: str, unit_type: UnitType, level: str, state: str | None
) -> tuple[str, list[str]]:
    """Return the name to search and more words that people use for this kind of body."""
    extra: list[str] = []
    if unit_type == "municipality" and not _PLAIN_CITY.match(name):
        extra += ["city"]
    elif unit_type in _SCHOOLS:
        extra += ["unified"] if "UNIF" in name.split() else []
        extra += ["school"] if "COLLEGE" not in name else []
        extra += ["parish"] if state == "LA" else []
    elif unit_type == "pension_system":
        extra += ["pension", "retirement"]
        first, _, rest = name.partition(" ")
        if state is not None and (level == "0" or first == state):
            # A state's plan starts with its postal code, which can look like a short form.
            name = rest if first == state else name
            extra += _words(f"{state} {_STATE_NAMES[state]}")
        words = _words(name)
        if level == "0" and any(_STATE_PERS.fullmatch(word) for word in words):
            extra += _SHORT_FORMS["pers"]
        # SERS stands for state employees, and the file says so, or else for school employees.
        if "sers" in words and "state" not in words:
            extra += ["school", "employees"]
    return name, extra


def _unit(sheet: str, cell: Callable[[str], str | None]) -> _Unit:
    unit_id, name = cell("CENSUS_ID_PID6"), cell("UNIT_NAME")
    if not unit_id or not name:
        raise UpstreamError(f"{_CENSUS} sheet {sheet} has a row without an ID or a name")
    level = _code_and_label(cell("UNIT_TYPE"))[0]
    unit_type = _SHEETS[sheet] or _GENERAL_CODES.get(level)
    if unit_type is None:
        raise UpstreamError(f"{_CENSUS} sheet {sheet} has a new UNIT_TYPE: {level}")
    website, host, web_page, web_fault = _web(cell("WEB_ADDRESS"))
    county = cell("COUNTY_AREA_NAME")
    own_words = frozenset(_words(f"{name} {county or ''} {cell('CITY') or ''}"))
    title, withheld = _office_title(cell("TITLE"), own_words)
    population = _number(cell("POPULATION"))
    enrollment = _number(cell("SCHOOL_ENROLLMENT"))
    lines = [line for column in ("ADDRESS1", "ADDRESS2") if (line := cell(column))]
    address, box, name_cut = _address(lines, own_words)
    state_fips = _padded(cell("FIPS_STATE"), 2) or ""
    state = _STATE_FIPS.get(state_fips)
    known_as, extra = _known_as(name, unit_type, level, state)
    parent = cell("PARENT_CENSUS_ID_PID6")
    return _Unit(
        id=unit_id,
        name=name,
        known_as=known_as,
        extra_words=tuple(extra),
        text=_search_text(known_as, extra=extra),
        unit_type=unit_type,
        sheet=sheet,
        form=cell("POLITICAL_CODE_DESCRIPTION"),
        function=cell("FUNCTION_NAME"),
        level=cell("SCHOOL_LEVEL_DESCRIPTION"),
        title=title,
        title_withheld=withheld,
        has_staff=not _STAFF_WORDS.isdisjoint(_words(cell("TITLE") or ""))
        and _code_and_label(cell("FUNCTION_NAME"))[0] not in _HOME_RUN_FUNCTIONS,
        address=address,
        box=box,
        name_cut=name_cut,
        city=cell("CITY"),
        mail_state=cell("STATE"),
        zip=_padded(cell("ZIP"), 5),
        zip4=_padded(cell("ZIP4"), 4),
        state=state,
        state_fips=state_fips,
        county_fips=_padded(cell("FIPS_COUNTY"), 3),
        place_fips=_padded(cell("FIPS_PLACE"), 5),
        county=county,
        website=website,
        host=host,
        web_page=web_page,
        web_fault=web_fault,
        population=population,
        population_year=_number(cell("POPULATION_SOURCE_YEAR")),
        enrollment=enrollment,
        enrollment_year=_number(cell("ENROLLMENT_YEAR")),
        active=cell("ACTIVE") != "N",
        parent_id=parent,
        parent_name=cell("PARENT_UNIT_NAME"),
        parent_level=_PARENT_LEVELS.get(level) if parent else None,
    )


def _read_sheet(sheet: str, data: bytes, strings: list[str]) -> list[_Unit]:
    units: list[_Unit] = []
    columns: dict[str, str] = {}

    def use(row: dict[str, str]) -> None:
        if not columns:
            columns.update({name: letter for letter, name in row.items()})
            for needed in (*_COMMON_COLUMNS, *_EXTRA_COLUMNS[sheet]):
                if needed not in columns:
                    raise UpstreamError(
                        f"{_CENSUS} sheet {sheet} no longer has the column {needed}"
                    )
            return
        units.append(_unit(sheet, lambda name: row.get(columns.get(name, ""))))

    _sheet_rows(data, strings, use)
    if not units:
        raise UpstreamError(f"{_CENSUS} sheet {sheet} has no rows")
    return units


def _open_zip(content: bytes) -> zipfile.ZipFile:
    archive = zipfile.ZipFile(io.BytesIO(content))
    if sum(item.file_size for item in archive.infolist()) > _MAX_UNZIPPED:
        raise UpstreamError(f"{_CENSUS} file unpacks to more than {_MAX_UNZIPPED:,} bytes")
    return archive


def _parse_units(content: bytes) -> tuple[list[_Unit], dict[str, str], dict[str, int]]:
    units: list[_Unit] = []
    try:
        with _open_zip(content) as archive:
            books = [name for name in archive.namelist() if name.lower().endswith(".xlsx")]
            if len(books) != 1:
                raise UpstreamError(f"{_CENSUS} archive holds {len(books)} workbooks, not one")
            inner = archive.read(books[0])
        with _open_zip(inner) as book:
            paths = _sheet_paths(book)
            strings = _shared_strings(book.read("xl/sharedStrings.xml"))
            for sheet in _SHEETS:
                if sheet not in paths:
                    raise UpstreamError(f"{_CENSUS} workbook no longer has the sheet {sheet}")
                units.extend(_read_sheet(sheet, book.read(paths[sheet]), strings))
    except (
        zipfile.BadZipFile,
        zlib.error,
        expat.ExpatError,
        ParseError,
        DefusedXmlException,
        KeyError,
        IndexError,
    ) as exc:
        raise UpstreamError(f"{_CENSUS} file could not be read: {type(exc).__name__}") from exc
    names = {unit.id: unit.name for unit in units}
    if len(names) != len(units):
        raise UpstreamError(f"{_CENSUS} file repeats an ID")
    units = [
        unit._replace(parent_name=names.get(unit.parent_id, unit.parent_name))
        if unit.parent_id
        else unit
        for unit in units
    ]
    return units, *_own_hosts(units)


_KEEP_CAPITALS = frozenset(
    (
        "BOCES CID ERS ESD EMS HUD ID II III ISD IV JPA LID LOSAP MTA MUD PERA PERS PUD "
        "REAA RTA SAU SID TIF US USA USD VI VII VIII WCID YMCA"
    ).split()
)
_PLAIN_SHORT_WORDS = frozenset(
    (
        "BCH BD BLDG BNFT BR BRD CNCL CNTR CR CT CTL CTR CTRL CTS DCH DPT DR DST FD FND FR "
        "FT GRP GRV GT HGHT HGTS HLTH HTS JR JT LCL LK LN LT LTD LWR MC MGMT MGT MR MT MTN "
        "MTS PCT PK PL PLT PRK PT RD RVR SCH SCHL SCHLS SCHS SPG SPGS SPL SPR SQ SR ST SVC "
        "SVCS TWN TWNS TWP TWPS VLG WTR"
    ).split()
)
_SMALL_WORDS = frozenset("of and the for in at by on to".split())


def _pretty(text: str, keep: str | None = None) -> str:
    """Ordinary capitals for a name the file prints in capitals. Letters never change."""

    def fix(match: re.Match[str]) -> str:
        word = match[0]
        letters_only = word.isalpha() and not set(word) & set("AEIOUY")
        if (
            word in _KEEP_CAPITALS
            or (letters_only and word not in _PLAIN_SHORT_WORDS)
            or (word == keep and match.start() == 0)
        ):
            return word
        if match.start() and word.lower() in _SMALL_WORDS:
            return word.lower()
        if re.match(r"MC[A-Z]{3}", word):
            return "Mc" + word[2:].capitalize()
        if re.match(r"[OD]'[A-Z]{2}", word):
            return word[:2] + word[2:].capitalize()
        return word.capitalize()

    return re.sub(r"[A-Z0-9][A-Z0-9']*", fix, " ".join(text.split()))


def _label(value: str | None) -> str | None:
    return _code_and_label(value)[1].capitalize() or None


def _shows_street(unit: _Unit, own_site: bool) -> bool:
    """Say whether the address is an office. When that is not clear it may be a home."""
    if unit.name_cut or _HOME_ADDRESS.search(unit.address):
        return False
    enough = _STAFFED_SIZE.get(unit.unit_type)
    large = enough is not None and (unit.population or unit.enrollment or 0) >= enough
    return (own_site and (large or unit.has_staff)) or (large and unit.unit_type != "township")


def _shown_address(unit: _Unit, own_site: bool) -> tuple[str | None, bool]:
    """Return the address to show, and whether part of it is left out."""
    line = unit.address if _shows_street(unit, own_site) else unit.box
    cut = unit.name_cut or line != unit.address
    # The last four digits of a ZIP can stand for one house.
    zip_code = f"{unit.zip}-{unit.zip4}" if unit.zip and unit.zip4 and not cut else unit.zip
    state_zip = " ".join(p for p in (unit.mail_state, zip_code) if p)
    return ", ".join(p for p in (line, unit.city, state_zip) if p) or None, cut


def _unit_row(unit: _Unit, owners: dict[str, str], sharing: dict[str, int]) -> dict[str, JsonValue]:
    own = unit.host is not None and owners.get(unit.host) == unit.id
    web_note = unit.web_fault
    if unit.host and not own:
        others = sharing.get(unit.host, 1) - 1
        web_note = "Not confirmed as this body's own site."
        if others:
            listed = "body lists" if others == 1 else "bodies list"
            web_note += f" {others:,} other public {listed} it."
    address, address_cut = _shown_address(unit, own)
    county_fips = f"{unit.state_fips}{unit.county_fips}" if unit.county_fips else None
    place = unit.place_fips
    return {
        "name": _pretty(unit.name, unit.state if unit.unit_type == "pension_system" else None),
        "published_name": unit.name,
        "unit_type": unit.unit_type,
        "government_form": _pretty(unit.form) if unit.form else None,
        "function": _label(unit.function),
        "school_level": _label(unit.level),
        "state": unit.state,
        "county": _pretty(unit.county) if unit.county else None,
        "address": address,
        "address_note": (
            "Part of the address is left out. It may name a person or be a private home."
            if address_cut
            else None
        ),
        "city": _pretty(unit.city) if unit.city else None,
        "website": unit.website,
        "domain": unit.host if own else None,
        "website_note": web_note,
        "population": unit.population,
        "population_year": unit.population_year,
        "enrollment": unit.enrollment,
        "enrollment_year": unit.enrollment_year,
        "contact_title": unit.title,
        "contact_title_note": (
            "The file's entry was not recognized as an office title, so it is left out."
            if unit.title_withheld
            else None
        ),
        "active": unit.active,
        "parent_name": _pretty(unit.parent_name) if unit.parent_name else None,
        "parent_type": unit.parent_level,
        "parent_census_government_id": unit.parent_id,
        "census_government_id": unit.id,
        "state_fips": unit.state_fips or None,
        "county_fips": county_fips,
        "place_fips": (
            f"{unit.state_fips}{place}" if place and unit.unit_type == "municipality" else None
        ),
        "county_subdivision_fips": (
            f"{county_fips}{place}"
            if place and county_fips and unit.unit_type == "township"
            else None
        ),
        "source_sheet": unit.sheet,
        "source_url": _CENSUS_URL,
    }


class _Match(NamedTuple):
    units: list[_Unit]
    dormant: int
    dependent: int
    cities: list[_Unit]
    county_note: str | None


def _largest_first(value: int | None) -> int:
    return 1 if value is None else -value


def _between(value: int | None, low: int | None, high: int | None) -> bool:
    return value is not None and value >= (low or 0) and (high is None or value <= high)


_BOROUGHS = frozenset(
    "bronx brooklyn kings manhattan queens richmond statenisland thebronx".split()
)


def _county_choice(units: Sequence[_Unit], name: str, state: str | None) -> tuple[str, str | None]:
    """Return the county to look for, and a note when the file has no county by that name."""
    wanted = _county_key(name)
    known = {
        _county_key(u.county): u.county for u in units if u.county and state in (None, u.state)
    }
    if wanted in known:
        return wanted, None
    # Philadelphia is listed as Philadelphia City, and no plain county shares the name there.
    if f"{wanted}city" in known:
        return f"{wanted}city", None
    note = f"The file has no county called {name}{f' in {state}' if state else ''}."
    if wanted in _BOROUGHS and state in (None, "NY"):
        return wanted, f"{note} The five boroughs of New York are listed as New York City."
    names = sorted(known) if len(known) <= 12 else get_close_matches(wanted, known, 5)
    if names:
        note += f" It does have {', '.join(_pretty(known[each]) for each in names)}."
    return wanted, note


def _tests(options: UnitSearch, county: str | None) -> list[Callable[[_Unit], bool]]:
    """One test for each filter except the name and the kind of body."""
    tests: list[Callable[[_Unit], bool]] = []
    if options.state:
        tests.append(lambda u: u.state == options.state)
    if options.function:
        codes = _FUNCTIONS[options.function]
        tests.append(lambda u: _code_and_label(u.function)[0] in codes)
    if options.city:
        city = _place_key(options.city)
        tests.append(lambda u: u.city is not None and _place_key(u.city) == city)
    if county:
        tests.append(lambda u: u.county is not None and _county_key(u.county) == county)
    if options.wants_population:
        people = options.min_population, options.max_population
        tests.append(lambda u: _between(u.population, *people))
    if options.wants_enrollment:
        students = options.min_enrollment, options.max_enrollment
        tests.append(lambda u: _between(u.enrollment, *students))
    return tests


def _cities_for_county(
    units: Sequence[_Unit], fitting: Sequence[_Unit], options: UnitSearch
) -> list[_Unit]:
    """Return the cities that fit a search for counties, where no county government exists."""
    asked = _words(options.query or "")
    if options.unit_type != "county" and (options.unit_type or "county" not in asked):
        return []
    governed = {(u.state, u.county) for u in units if u.unit_type == "county"}
    cities = [
        u
        for u in fitting
        if u.unit_type == "municipality"
        and u.active
        and u.county is not None
        and (u.state, u.county) not in governed
    ]
    matches = _matcher(" ".join(word for word in asked if word != "county"))
    named = {(u.state, u.county) for u in cities if matches(_search_text(u.name, u.county))}
    return [u for u in cities if (u.state, u.county) in named]


def _merged_city(unit: _Unit) -> str | None:
    """The city in the name of a merged government, such as Nashville in Nashville-Davidson."""
    if _PLAIN_CITY.match(unit.name):
        return None
    parts = re.split(r"-| AND ", unit.name.partition(" OF ")[2])
    return "".join(_place_words(next((p for p in parts if "COUNTY" not in p), parts[0])))


def _closeness(query: str) -> Callable[[_Unit], int]:
    """Rank a name: 0 is a government's own name, higher is less like the query."""
    matches, matches_all = _matcher(query, _strict), _matcher(query, _strict, all_words=True)
    place = "".join(_place_words(" ".join(_query_words(query))))
    forms = _FORM_WORDS & set(_words(query))

    def rank(unit: _Unit) -> int:
        name = " ".join(_query_words(unit.name))
        same_form = not forms or forms == _FORM_WORDS & set(_words(name))
        if unit.unit_type in _GENERAL and same_form and "".join(_place_words(name)) == place:
            return 0
        if unit.unit_type == "municipality" and forms <= {"city"} and _merged_city(unit) == place:
            return 0
        text = _search_text(unit.known_as, extra=unit.extra_words, fold=_strict)
        if unit.unit_type != "pension_system":
            return 1 if matches(text) else 2
        # Many plans share a place, so the one whose own name has each typed word comes first.
        if matches_all(_search_text(unit.name, fold=_strict)):
            return 1
        return 2 if matches_all(text) else 3

    return rank


def _select(units: Sequence[_Unit], options: UnitSearch) -> _Match:
    """Return the matches in order, with counts of what was left out."""
    if options.function:
        codes = _FUNCTIONS[options.function]
        if not any(_code_and_label(u.function)[0] in codes for u in units):
            raise UpstreamError(f"{_CENSUS} no longer uses the function codes {', '.join(codes)}")
    county, county_note = (
        _county_choice(units, options.county, options.state) if options.county else (None, None)
    )
    tests = _tests(options, county)
    fitting = [u for u in units if all(test(u) for test in tests)]
    cities = _cities_for_county(units, fitting, options)
    if options.query:
        matches = _matcher(options.query)
        fitting = [u for u in fitting if matches(u.text)]
    dependent = 0
    if options.unit_type:
        if options.unit_type == "school_district":
            dependent = sum(u.unit_type == "dependent_school_district" for u in fitting)
        fitting = [u for u in fitting if u.unit_type == options.unit_type]
    found = [u for u in fitting if u.active] if options.active_only else fitting
    by_name = None if "sort" in options.model_fields_set else options.query
    close = _closeness(by_name) if by_name else None

    def order(unit: _Unit) -> tuple[int, int, int, str, int, str]:
        sizes = (_largest_first(unit.population), _largest_first(unit.enrollment))
        if options.sort == "name":
            sizes = (0, 0)
        elif options.sort == "enrollment":
            sizes = (sizes[1], sizes[0])
        return (close(unit) if close else 0, *sizes, unit.name, len(unit.id), unit.id)

    ordered = sorted(found, key=order)
    return _Match(ordered, len(fitting) - len(found), dependent, cities, county_note)


class CensusUnitsAdapter(SourceAdapter):
    provider_id = _CENSUS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(_CENSUS_TTL)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"units.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Census Bureau List of Governments",
            description=(
                "Every US county, city, town, special district, school district and public pension "
                "system, with address, website, population or enrollment."
            ),
            homepage="https://www.census.gov/programs-surveys/gus.html",
            license="U.S. Government work, public domain in the United States",
            attribution="U.S. Census Bureau",
            capabilities=(
                CapabilityDescriptor(
                    id="units.search",
                    summary=(
                        "Build a list of local governments to sell to, such as cities, counties, "
                        "school districts and water or fire districts, by state, population, "
                        "enrollment or name, with address and website."
                    ),
                    input_model=UnitSearch,
                ),
            ),
        )

    async def _load(self) -> _Units:
        file = await read_file(
            self._http,
            self._settings,
            provider=self.provider_id,
            url=_CENSUS_URL,
            allowed_hosts=(_CENSUS_HOST,),
            max_bytes=_CENSUS_MAX_BYTES,
        )
        units, owners, sharing = await asyncio.to_thread(_parse_units, file.content)
        return _Units(
            units, owners, sharing, _day(file.modified), file.fetched_at.date().isoformat()
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "units.search" or not isinstance(options, UnitSearch):
            raise UpstreamError("Expected units.search")
        held = await self._memory.remember("units", self._load)
        match = await asyncio.to_thread(_select, held.units, options)
        found = match.units
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for unit in found[options.offset : options.offset + options.limit]:
            row = _unit_row(unit, held.owners, held.sharing)
            rows.append(row)
            items.append(self._organization(unit, row))
        return AdapterResult(
            data={
                "units": rows,
                "count": len(rows),
                "total": len(found),
                "file_period": _CENSUS_PERIOD,
                "file_published": held.modified,
                "read_on": held.read_on,
                "note": _units_note(options, match),
            },
            primitives=items,
            source_urls=[_CENSUS_URL],
            page=_page(options.offset, len(rows), len(found)),
            cache_ttl_seconds=86_400,
        )

    def _organization(self, unit: _Unit, row: dict[str, JsonValue]) -> Organization:
        name = str(row["name"])
        identifiers = {
            key: str(row[key])
            for key in (
                "census_government_id",
                "state_fips",
                "county_fips",
                "place_fips",
                "county_subdivision_fips",
                "domain",
            )
            if row[key]
        }
        city = row["city"] if unit.mail_state == unit.state else None
        return Organization(
            id=f"{self.provider_id}:{unit.id}",
            provider=self.provider_id,
            title=name,
            name=name,
            headquarters=str(row["address"]) if row["address"] else None,
            location=", ".join(str(p) for p in (city, unit.state) if p) or None,
            website=unit.website,
            industry=_INDUSTRY[unit.unit_type],
            identifiers=identifiers,
            url=_CENSUS_URL,
            attributes={key: value for key, value in row.items() if value is not None},
        )


def _ends_with_state(query: str, found: bool) -> bool:
    """Say whether a state seems to stand at the end of a name, as in Springfield IL."""
    text = " ".join(_words(query))
    code = text.rpartition(" ")[2]
    # A name can end with a state, as New York does, and CO can mean county.
    named = not found and any(text.endswith(f" {name}") for name in US_STATES)
    return named or (code.upper() in _STATES and not (found and code in _SHORT_FORMS))


def _nothing_note(options: UnitSearch, county_note: str | None) -> list[str]:
    kind = "active public body" if options.active_only else "public body"
    parts = [f"No {kind} in the file fits."]
    if county_note:
        return [*parts, county_note]
    if options.query:
        parts.append("Try fewer name words, or the full words behind an acronym.")
    parts.append(
        "The file covers the 50 states and DC. It has no territories, tribes, state or federal "
        "agencies, or departments of a city or county."
    )
    return parts


def _units_note(options: UnitSearch, match: _Match) -> str:
    parts = [] if match.units else _nothing_note(options, match.county_note)
    found = bool(match.units)
    if options.query and options.state is None and _ends_with_state(options.query, found):
        parts.append("If query ends in a state, put the state in state and not in query.")
    if match.dormant:
        parts.append(f"{match.dormant:,} dormant left out. Set active_only to false to see them.")
    if match.dependent:
        parts.append(
            f"{match.dependent:,} more school systems fit but are run by a county, city or state. "
            "Use unit_type dependent_school_district to see them."
        )
    if match.cities:
        how = "Use unit_type municipality"
        if options.query:
            # A name search looks at names only, and few cities have the county in theirs.
            places = {f"{_pretty(u.county or '')} and state {u.state}" for u in match.cities}
            how += f", county {min(places)}" if len(places) == 1 else " and put the name in county"
            how += ", and leave out query,"
        parts.append(
            "Some counties have no government of their own, and a city such as Philadelphia does "
            f"their work. {how} to see {len(match.cities):,} "
            f"{'city or town' if len(match.cities) == 1 else 'cities and towns'} in such counties."
        )
    if options.function not in (None, "multi_function", "other_single_function"):
        parts.append(
            "Most districts with several services are under multi_function, so this can miss some."
        )
    if match.units:
        parts.append(
            "Population is given only for counties, cities and townships, enrollment only for "
            "school districts. A county's population includes its cities, so do not add them up. "
            "Websites are mostly self reported and some are old, so check dotgov-domains for a "
            "newer .gov name. The file has no phone, email or budget. Names of people are left out."
        )
    return " ".join(parts)


def _day(value: datetime | None) -> str | None:
    return value.date().isoformat() if value else None


# ---------------------------------------------------------------------------
# .gov registry
# ---------------------------------------------------------------------------

DomainType = Literal[
    "city",
    "county",
    "state_or_territory",
    "special_district",
    "school_district",
    "tribal",
    "interstate",
    "federal",
    "federal_executive",
    "federal_legislative",
    "federal_judicial",
]
_DOMAIN_TYPES: dict[DomainType, tuple[str, ...]] = {
    "city": ("City",),
    "county": ("County",),
    "state_or_territory": ("State or territory",),
    "special_district": ("Special district",),
    "school_district": ("School district",),
    "tribal": ("Tribal",),
    "interstate": ("Interstate",),
    "federal": ("Federal", "Federal - Executive", "Federal - Legislative", "Federal - Judicial"),
    "federal_executive": ("Federal - Executive",),
    "federal_legislative": ("Federal - Legislative",),
    "federal_judicial": ("Federal - Judicial",),
}


def _gov_domain(text: str) -> str | None:
    """Return the registered .gov domain when the text is one host or web address."""
    host = re.split(r"[/?#:]", re.sub(r"^https?://", "", text.lower()), maxsplit=1)[0].rstrip(".")
    if not re.fullmatch(r"(?:[a-z0-9-]+\.)+gov", host):
        return None
    return ".".join(host.split(".")[-2:])


class DomainSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the name of the organization or office, in any order, such as Travis County. "
            "A domain or web address works too, such as austintexas.gov. A city name also finds "
            "city domains registered there."
        ),
    )
    domain: str | None = Field(
        default=None,
        min_length=5,
        max_length=253,
        description="One exact .gov domain, such as phila.gov. A web address is shortened to it.",
    )
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Two-letter state or territory code in the registration, such as PA.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="City in the registration, such as Harrisburg.",
    )
    domain_type: DomainType | None = Field(
        default=None,
        description="Kind of government. federal covers all three branches.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(
        default=0, ge=0, le=100_000, description="Rows to skip. Use next_cursor for the next page."
    )

    _state = field_validator("state")(_check_state)
    _query = field_validator("query")(_check_words)

    @field_validator("domain")
    @classmethod
    def check_domain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (domain := _gov_domain(value)) is None:
            raise ValueError("Use a domain that ends in .gov, such as phila.gov")
        return domain

    @model_validator(mode="after")
    def check_scope(self) -> DomainSearch:
        self.query, self.state = _split_state(self.query, self.state)
        if not any((self.query, self.domain, self.state, self.city, self.domain_type)):
            raise ValueError("Narrow the search with query, domain, state, city or domain_type")
        return self


class _Domain(NamedTuple):
    domain: str
    domain_type: str
    organization: str
    suborganization: str | None
    city: str | None
    state: str | None
    text: str


_DOMAIN_COLUMNS = (
    "Domain name",
    "Domain type",
    "Organization name",
    "Suborganization name",
    "City",
    "State",
)


def _parse_domains(content: bytes) -> list[_Domain]:
    try:
        reader = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
        header = [name.strip() for name in next(reader, [])]
        for needed in _DOMAIN_COLUMNS:
            if needed not in header:
                raise UpstreamError(f"{_DOTGOV} file no longer has the column {needed}")
        places = [header.index(name) for name in _DOMAIN_COLUMNS]
        found: list[_Domain] = []
        for row in reader:
            if not row:
                continue
            if len(row) != len(header):
                raise UpstreamError(f"{_DOTGOV} line {reader.line_num} has {len(row)} columns")
            # An address typed into a name column would be a mailbox, so it is dropped as well.
            cells = [
                None if text in ("", "(blank)") or "@" in text else text
                for text in (" ".join(row[place].split()) for place in places)
            ]
            domain, kind, organization, office, city, state = cells
            if not domain or not kind:
                raise UpstreamError(f"{_DOTGOV} line {reader.line_num} has no domain or type")
            domain = domain.lower()
            label = domain.removesuffix(".gov")
            found.append(
                _Domain(
                    domain,
                    kind,
                    organization or domain,
                    office,
                    city,
                    state,
                    _search_text(organization, office, extra=_words(label)),
                )
            )
    except (UnicodeDecodeError, csv.Error) as exc:
        raise UpstreamError(f"{_DOTGOV} file could not be read: {type(exc).__name__}") from exc
    if not found:
        raise UpstreamError(f"{_DOTGOV} file has no rows")
    return sorted(found)


def _rank_domains(domains: Sequence[_Domain], query: str) -> list[_Domain]:
    """Put the domain itself first, then the exact name, city domains registered there, the rest."""
    if one := _gov_domain(query):
        return [d for d in domains if d.domain == one]
    query = re.sub(r"(?i)\.gov\b", "", query)
    matches = _matcher(query)
    joined = "".join(_words(query))
    name = sorted(_query_words(query))
    # "Dallas County" is not the city of Dallas.
    city = "" if "county" in name else "".join(_place_words(query))

    def rank(domain: _Domain) -> int | None:
        label = domain.domain.removesuffix(".gov")
        if joined in ("".join(_words(label)), "".join(_full_words(label))):
            return 0
        if sorted(_query_words(domain.organization)) == name:
            return 1
        if (
            city
            and domain.domain_type == "City"
            and "".join(_place_words(domain.city or "")) == city
        ):
            return 2
        return 3 if matches(domain.text) else None

    ranked = [(at, domain) for domain in domains if (at := rank(domain)) is not None]
    return [domain for _, domain in sorted(ranked, key=lambda each: each[0])]


def _select_domains(domains: Sequence[_Domain], options: DomainSearch) -> list[_Domain]:
    found = list(domains)
    if options.domain:
        found = [d for d in found if d.domain == options.domain]
    if options.state:
        found = [d for d in found if d.state == options.state]
    if options.city:
        city = _place_key(options.city)
        found = [d for d in found if d.city and _place_key(d.city) == city]
    if options.domain_type:
        kinds = _DOMAIN_TYPES[options.domain_type]
        if not any(d.domain_type in kinds for d in domains):
            raise UpstreamError(f"{_DOTGOV} no longer uses the domain type {kinds[0]}")
        found = [d for d in found if d.domain_type in kinds]
    if options.query:
        found = _rank_domains(found, options.query)
    return found


class DotGovAdapter(SourceAdapter):
    provider_id = _DOTGOV

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory(float(_DOTGOV_TTL))
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"domains.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name=".gov Domain Registry",
            description=(
                "Every registered .gov domain with the government organization behind it, its "
                "city, state and kind."
            ),
            homepage="https://github.com/cisagov/dotgov-data",
            license="CC0-1.0",
            attribution="Cybersecurity and Infrastructure Security Agency (CISA), .gov registry",
            capabilities=(
                CapabilityDescriptor(
                    id="domains.search",
                    summary=(
                        "Find the official .gov website of a city, county, state or federal "
                        "agency, or see which government owns a .gov domain."
                    ),
                    input_model=DomainSearch,
                ),
            ),
        )

    async def _load(self) -> tuple[list[_Domain], date]:
        file = await read_file(
            self._http,
            self._settings,
            provider=self.provider_id,
            url=_DOTGOV_URL,
            allowed_hosts=(_DOTGOV_HOST,),
            max_bytes=_DOTGOV_MAX_BYTES,
        )
        return await asyncio.to_thread(_parse_domains, file.content), file.fetched_at.date()

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "domains.search" or not isinstance(options, DomainSearch):
            raise UpstreamError("Expected domains.search")
        domains, read_on = await self._memory.remember("domains", self._load)
        found = await asyncio.to_thread(_select_domains, domains, options)
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for each in found[options.offset : options.offset + options.limit]:
            website = f"https://{each.domain}"
            place = ", ".join(p for p in (each.city, each.state) if p) or None
            rows.append(
                {
                    "domain": each.domain,
                    "organization": each.organization,
                    "suborganization": each.suborganization,
                    "domain_type": each.domain_type,
                    "city": each.city,
                    "state": each.state,
                    "website": website,
                    "source_url": _DOTGOV_PAGE,
                }
            )
            items.append(
                Organization(
                    id=f"{self.provider_id}:{each.domain}",
                    provider=self.provider_id,
                    title=f"{each.organization} ({each.domain})",
                    name=each.organization,
                    location=place,
                    website=website,
                    industry=each.domain_type,
                    identifiers={"domain": each.domain},
                    url=_DOTGOV_PAGE,
                    attributes={
                        "suborganization": each.suborganization,
                        "domain_type": each.domain_type,
                        "city": each.city,
                        "state": each.state,
                        "listed_on": read_on.isoformat(),
                    },
                )
            )
        note = (
            "The list shows who registered each domain. It does not show that a website runs "
            "there, and one organization can hold several domains. Many public bodies use .org, "
            ".com or .us instead. The registry updates the file daily and prints no date in it, "
            "so read_on is the day it was read."
        )
        if options.query and not options.city and not _gov_domain(options.query):
            note = (
                "Some entries name an office and not its government, so also search by city and "
                f"state. {note}"
            )
        if not found:
            note = (
                "No registered .gov domain in the file fits. Many public bodies use .org, .com or "
                ".us instead. Try fewer words, or use city and state. Some entries name an office "
                "and not the government it belongs to."
            )
        return AdapterResult(
            data={
                "domains": rows,
                "count": len(rows),
                "total": len(found),
                "read_on": read_on.isoformat(),
                "note": note,
            },
            primitives=items,
            source_urls=[_DOTGOV_PAGE, _DOTGOV_URL],
            page=_page(options.offset, len(rows), len(found)),
            cache_ttl_seconds=_DOTGOV_TTL,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CensusUnitsAdapter(settings, http), DotGovAdapter(settings, http)]
