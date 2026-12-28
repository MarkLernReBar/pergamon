"""US school districts, public schools and colleges from the Urban Institute Education Data API.

The API joins yearly files of the US Department of Education and the Census Bureau. Each file has
its own newest year, and money lags by years. So the newest year of a file is read from the API
first, and every group of figures carries its school year.

The API filters on a state or an ID and never on a name, a city or a county. A search therefore
reads the file of one state and picks the rows here. The server keeps an answer for a year once it
has built it, so only the first read of a large state is slow.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from difflib import get_close_matches
from importlib.resources import files
from typing import Any, Literal, TypeVar, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization
from pergamon.providers.base import SourceAdapter
from pergamon.providers.pilot_degrees import (
    URL as PILOT_LIST,
)
from pergamon.providers.pilot_degrees import PilotCollege, PilotDegrees, PilotList, match
from pergamon.providers.school_learners import LearnerFile, LearnerFiles, Learners
from pergamon.providers.utils import as_list, as_object, if_read, site_fields, web_address

HOST = "educationdata.urban.org"
ALLOWED_HOSTS = (HOST,)
_API = f"https://{HOST}/api/v1/"
_DOCUMENTATION = f"https://{HOST}/documentation/"
_PAGE_ROWS = 10_000
_MAX_BYTES = 40_000_000
_MAIN_SECONDS = 60.0
_EXTRA_SECONDS = 12.0
# These two small files answer at once or hang, and the gateway asks a second time.
_INDEX_SECONDS = 5.0
_CACHE_SECONDS = 21_600

DISTRICTS = "school-districts/ccd/directory/{year}/"
FINANCE = "school-districts/ccd/finance/{year}/"
POVERTY = "school-districts/saipe/{year}/"
SCHOOLS = "schools/ccd/directory/{year}/"
INTERNET = "schools/crdc/internet-access/{year}/"
SUPPORT = "schools/crdc/teachers-staff/{year}/"
COLLEGES = "college-university/ipeds/directory/{year}/"
# The columns that every search of a file needs.
_NEEDED = {
    DISTRICTS: ("leaid", "lea_name"),
    SCHOOLS: ("ncessch", "school_name", "leaid", "fips"),
    COLLEGES: ("unitid", "inst_name", "fips"),
}
TUITION = "college-university/ipeds/academic-year-tuition/{year}/"
RATIO = "college-university/ipeds/student-faculty-ratio/{year}/"
FALL = "college-university/ipeds/fall-enrollment/{year}/{level_of_study}/race/sex/"
COLLEGE_FINANCE = "college-university/ipeds/finance/{year}/"
PROGRAMS = "college-university/ipeds/completions-cip-6/{year}/"
# The last year with English learners in this file. The column is blank in every newer one so far,
# so school_learners.py reads newer counts, and this year stands in when they cannot be read.
_LEARNERS_YEAR = 2021
_LEARNERS = "english_language_learners"

_CCD = "US Department of Education Common Core of Data"
_CRDC = "US Department of Education Civil Rights Data Collection"
_SAIPE = "US Census Bureau Small Area Income and Poverty Estimates"
_IPEDS = "US Department of Education Integrated Postsecondary Education Data System"

# Published column to returned field, and published code to label.
_FIELDS: dict[str, Any] = json.loads(
    files("pergamon.data").joinpath("schools_fields.json").read_text("utf-8")
)
_LABELS: dict[str, dict[str, JsonValue]] = _FIELDS["labels"]
# Titles of the 2020 Classification of Instructional Programs, by code.
_PROGRAM_TITLES: dict[str, str] = json.loads(
    files("pergamon.data").joinpath("schools_programs.json").read_text("utf-8")
)["titles"]
_MOST_PROGRAMS = 100
# Everyday words for a program, and words of its title.
_PROGRAM_WORDS = {
    "hvac": "heating air conditioning",
    "cdl": "truck driver",
    "emt": "emergency medical technician",
    "cna": "nursing assistant",
    "lpn": "practical nurse",
    "rn": "registered nurse",
    "flying": "pilot",
    "beauty": "cosmetology",
    "cooking": "culinary",
}

_FIPS = {
    code: int(number)
    for code, number in (
        part.split("=")
        for part in (
            "AL=1 AK=2 AZ=4 AR=5 CA=6 CO=8 CT=9 DE=10 DC=11 FL=12 GA=13 HI=15 ID=16 IL=17 IN=18 "
            "IA=19 KS=20 KY=21 LA=22 ME=23 MD=24 MA=25 MI=26 MN=27 MS=28 MO=29 MT=30 NE=31 NV=32 "
            "NH=33 NJ=34 NM=35 NY=36 NC=37 ND=38 OH=39 OK=40 OR=41 PA=42 RI=44 SC=45 SD=46 TN=47 "
            "TX=48 UT=49 VT=50 VA=51 WA=53 WV=54 WI=55 WY=56 AS=60 GU=66 MP=69 PR=72 VI=78 BIE=59"
        ).split()
    )
}
_STATES = {
    **US_STATES,
    "american samoa": "AS",
    "guam": "GU",
    "northern mariana islands": "MP",
    "puerto rico": "PR",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "washington dc": "DC",
    "bureau of indian education": "BIE",
}
# Counties with schools but without a district office, so the district file does not name them.
_MORE_COUNTIES = {
    "02164": "Lake and Peninsula Borough",
    "08014": "Broomfield County",
    "15001": "Hawaii County",
    "15007": "Kauai County",
    "15009": "Maui County",
    "21079": "Garrard County",
    "51165": "Rockingham County",
    "51580": "Covington city",
    "51595": "Emporia city",
    "51600": "Fairfax city",
}
# The newest school file comes out before NCES has placed the schools on the map.
_LOCATION = (
    "county_code",
    "latitude",
    "longitude",
    "urban_centric_locale",
    "cbsa",
    "csa",
    "congress_district_id",
    "state_leg_district_lower",
    "state_leg_district_upper",
)

DistrictType = Literal["regular", "charter", "service_agency", "specialized", "state_or_federal"]
_DISTRICT_TYPES: dict[DistrictType, tuple[int, ...]] = {
    "regular": (1, 2),
    "charter": (7,),
    "service_agency": (3, 4),
    "specialized": (9,),
    "state_or_federal": (5, 6),
}
SchoolLevel = Literal["preschool", "primary", "middle", "high", "other", "adult"]
_SCHOOL_LEVELS: dict[SchoolLevel, tuple[int, ...]] = {
    "preschool": (0,),
    "primary": (1,),
    "middle": (2,),
    "high": (3, 7),
    "other": (4, 5),
    "adult": (6,),
}
SchoolType = Literal["regular", "special_education", "vocational", "alternative"]
_SCHOOL_TYPES: dict[SchoolType, tuple[int, ...]] = {
    "regular": (1,),
    "special_education": (2,),
    "vocational": (3,),
    "alternative": (4, 5),
}
_CONTROLS = {"public": 1, "nonprofit": 2, "for_profit": 3}
# A pilot degree has a code of its own, but some of the largest colleges use the general one.
_PILOT_ASKED = re.compile(r"\b(?:pilots?|piloting|flight|flying|aviators?)\b", re.IGNORECASE)
_PILOT_CODES = ("490102", "490108")
_AVIATION_CODE = "490101"
_LENGTHS = {"four_year": (4,), "two_year": (2, 3), "less_than_two_year": (1,)}
_SIZES = {
    "under_1000": 1,
    "1000_to_4999": 2,
    "5000_to_9999": 3,
    "10000_to_19999": 4,
    "20000_and_more": 5,
}
# Closed, closed for now or inactive, and future. Both files use these numbers.
_CLOSED = (2, 6, 7)
# Later school files hold these two columns without any value.
_TITLE_I_YEAR = 2021
# The city reports as one district to some surveys and as 32 to others.
_NYC_OFFICE = "3620580"
_NYC_NOTE = (
    "New York City lists its schools and students under 32 geographic districts. Its money, child "
    "poverty, English learners of 2023-24, devices and support staff are for "
    f"the whole city under the ID {_NYC_OFFICE}. "
)

# Ways to rank districts by money. Each reads the finance file of the state.
_MONEY = {
    "total_spending": "exp_total",
    "instruction_spending": "exp_current_instruction_total",
    "building_upkeep_spending": "exp_current_operation_plant",
    "transportation_spending": "exp_current_student_transport",
    "food_spending": "exp_current_food_serv",
    "technology_spending": "exp_tech_supplies_services",
    "technology_equipment_spending": "exp_tech_equipment",
    "textbook_spending": "exp_textbooks",
    "construction_spending": "outlay_capital_construction",
    "equipment_spending": "outlay_capital_other_equip",
    "long_term_debt": "debt_longterm_outstand_end_fy",
    "title_i_revenue": "rev_fed_state_title_i",
}
DistrictOrder = Literal[
    "students",
    "english_learners",
    "child_poverty",
    "spending_per_student",
    "total_spending",
    "instruction_spending",
    "building_upkeep_spending",
    "transportation_spending",
    "food_spending",
    "technology_spending",
    "technology_equipment_spending",
    "textbook_spending",
    "construction_spending",
    "equipment_spending",
    "long_term_debt",
    "title_i_revenue",
]

_GRADES = {"PK": -1, "K": 0, **{str(grade): grade for grade in range(1, 14)}}
_GRADE_NAMES = {
    **{number: name for name, number in _GRADES.items()},
    14: "adult education",
    15: "ungraded",
}
_RESIDENCE = {1: "in_state", 2: "in_district", 3: "in_state", 4: "out_of_state"}
_STUDY = {1: "undergraduate", 2: "graduate", 3: "first_professional", 4: "postbaccalaureate"}

Row = dict[str, JsonValue]
Facts = dict[str, JsonValue]
_T = TypeVar("_T")


# Names and places

_FILLERS = frozenset(("THE", "OF", "AT", "AND", "FOR"))
_SCHOOL_WORDS = frozenset("SCHOOL SCHOOLS SCH SCHL SCHLS SCHS PUBLIC".split())
_DISTRICT_WORDS = _SCHOOL_WORDS | frozenset(
    "DISTRICT DISTRICTS DIST DISTR SD ISD CISD CUSD CCSD USD CSD MSD PSD UFSD UHSD CONSOLIDATED "
    "INDEPENDENT UNIFIED COMMUNITY COMM CITY COUNTY PARISH LOCAL AREA NO UNIT".split()
)
# Words that say nothing on their own when the rest of a name does not match.
_COMMON_WORDS = frozenset(
    "HIGH MIDDLE ELEMENTARY JUNIOR SENIOR ACADEMY UNIVERSITY COLLEGE INSTITUTE STATE ST N S E W "
    "CHARTER CENTER".split()
)
_ALIASES = {
    "SAINT": "ST",
    "MOUNT": "MT",
    "FORT": "FT",
    "NORTH": "N",
    "SOUTH": "S",
    "EAST": "E",
    "WEST": "W",
    "HEIGHTS": "HTS",
    "CO": "COUNTY",
    "CNTY": "COUNTY",
    "HS": "HIGH",
    "HSD": "HIGH",
    "CHSD": "HIGH",
    "MS": "MIDDLE",
    "ES": "ELEMENTARY",
    "ELEM": "ELEMENTARY",
    "JR": "JUNIOR",
    "SR": "SENIOR",
    "ACAD": "ACADEMY",
    "UNIV": "UNIVERSITY",
    "U": "UNIVERSITY",
    "COL": "COLLEGE",
    "COLL": "COLLEGE",
    "INST": "INSTITUTE",
}
_COUNTY_ENDING = re.compile(
    r" (COUNTY|PARISH|BOROUGH|CITY|MUNICIPALITY|MUNICIPIO|CENSUS AREA|PLANNING REGION|ISLAND)$"
)


def _words(text: str) -> list[str]:
    """The words of a name, so that St. Mary's H.S., Saint Marys High and ST MARYS H S match."""
    plain = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in plain if not unicodedata.combining(c)).upper()
    plain = " ".join(re.findall(r"[A-Z]+|\d+", re.sub(r"['\u2019`.]", "", plain)))
    plain = re.sub(r"(?<=\b[A-Z]) (?=[A-Z]\b)", "", plain)  # H S and A & M
    plain = re.sub(r"\bNYC\b", "NEW YORK CITY", plain)
    found = plain.replace("PENN STATE", "PENNSYLVANIA STATE").split()
    kept = [_ALIASES.get(word, word.lstrip("0") or word) for word in found]
    return [word for word in kept if word not in _FILLERS] or kept


def _pairs(words: Sequence[str]) -> dict[str, tuple[str, str]]:
    """Neighbours that may be written as one word, as in DE KALB and LA SALLE."""
    return {a + b: (a, b) for a, b in zip(words, words[1:], strict=False)}


def _place_key(text: str) -> str:
    return "".join(_words(text))


class _Wanted:
    """A typed name. Words such as school and district help the order but may be missing."""

    def __init__(self, words: list[str], generic: frozenset[str]) -> None:
        self.words = words
        self.generic = generic
        self.core = self._core(words)
        self.pairs = _pairs(words)
        self.numbered = any(word.isdigit() for word in words)

    def _core(self, words: list[str]) -> list[str]:
        return [word for word in words if word not in self.generic] or words

    def _same_but_for_common_words(self, name: list[str]) -> bool:
        """Baltimore City is not Baltimore County. Kansas City may be listed as Kansas City 33."""
        for one, other in (("CITY", "COUNTY"), ("COUNTY", "CITY")):
            if one in self.words and other in name and one not in name:
                return False
        return self._core([w for w in name if self.numbered or not w.isdigit()]) == self.core

    def rank(self, name: list[str]) -> int | None:
        """0 the same name, 1 but for common words, 2 holds the phrase, 3 holds the words."""
        have = {*name, *_pairs(name)}
        if not all(
            word in have or any(word in pair and one in have for one, pair in self.pairs.items())
            for word in self.core
        ):
            return None
        if name == self.words or "".join(name) == "".join(self.words):
            return 0
        if self._same_but_for_common_words(name):
            return 1
        return 2 if f" {' '.join(self.words)} " in f" {' '.join(name)} " else 3


def _named(
    rows: Sequence[Row], typed: str, columns: Sequence[str], generic: frozenset[str]
) -> tuple[list[tuple[int, Row]], str]:
    """Rows with this name and how near each is, and a note when the spelling had to give."""
    names = [
        (row, [_words(part) for c in columns for part in _text(row, c).split("|") if part])
        for row in rows
    ]

    def ranked(rank: Callable[[list[str]], int | None]) -> list[tuple[int, Row]]:
        found = (
            (min((r for n in many if (r := rank(n)) is not None), default=None), row)
            for row, many in names
        )
        return [(best, row) for best, row in found if best is not None]

    wanted = _Wanted(_words(typed), generic)
    if exact := ranked(wanted.rank):
        return exact, ""
    known = {word for _, many in names for name in many for word in (*name, *_pairs(name))}

    def repaired(word: str) -> str:
        """The nearest word. HISD is a short name and must not become ISD."""
        if word in known or len(word) < 4 or word.endswith("SD"):
            return word
        near = get_close_matches(word, known | generic, 1, 0.75 if len(word) > 5 else 0.85)
        return near[0] if near else word

    fixed = [repaired(word) for word in wanted.words]
    note = f"No name here holds {typed}. "
    wanted = _Wanted(fixed, generic)
    if fixed != _words(typed) and (near := ranked(wanted.rank)):
        return near, f"{note}The nearest spelling is {' '.join(fixed)}, so these are its matches. "
    telling = {*wanted.core} - _COMMON_WORDS

    def partly(name: list[str]) -> int | None:
        return 3 + len({*wanted.core} - {*name}) if telling & {*name} else None

    if len(wanted.core) > 1 and (some := ranked(partly)):
        return some, f"{note}These names hold only some of its words. "
    return [], f"{note}Try the full name, because most short names are not in this source. "


# Published values


def _number(value: JsonValue) -> int | float | None:
    """A figure, or None for the codes -1 not reported, -2 not applicable and -3 hidden."""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    if value in (-1, -2, -3):
        return None
    return int(value) if value == int(value) else round(value, 6)


def _text(row: Mapping[str, JsonValue], column: str) -> str:
    """Tidy text. A missing code can also be written as text."""
    value = row.get(column)
    text = "" if value is None else " ".join(str(value).split())
    return "" if text in ("-1", "-2", "-3") else text


def _code(row: Row, column: str) -> int | None:
    value = _number(row.get(column))
    return None if value is None else int(value)


_OWNER_LABEL = "The head of this school owns it. This may be a personal phone."
_AREA_CODES = frozenset(("unitid", "cbsa", "csa", "congress_district_id", "county_fips"))


def _published(row: Row, column: str) -> JsonValue:
    if column in _LABELS:
        code = _code(row, column)
        return None if code is None else _LABELS[column].get(str(code), f"Code {code}")
    if column in _AREA_CODES:
        return _text(row, column) or None
    if column.endswith("_fte"):
        return _number(row.get(column))
    if isinstance(row.get(column), str):
        return _text(row, column) or None
    return _number(row.get(column))


def _facts(row: Row, group: Mapping[str, str]) -> Facts:
    """The published fields of a group. A field without a value is left out."""
    found = ((name, _published(row, column)) for column, name in group.items())
    return {name: value for name, value in found if value is not None}


def _filled(facts: Facts) -> Facts:
    return {name: value for name, value in facts.items() if value not in (None, "", [], {})}


def _school_year(year: int) -> str:
    return f"{year}-{(year + 1) % 100:02d}"


def _phone(text: str) -> str | None:
    """A phone number. Colleges put an extension right behind the ten digits."""
    digits = re.sub(r"\D", "", text)
    if len(digits) > 10 and digits[0] == "1":  # The country code. No area code starts with 1.
        digits = digits[1:]
    if len(digits) < 10:
        return text or None
    extension = f" ext. {digits[10:]}" if len(digits) > 10 else ""
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:10]}{extension}"


def _address(row: Row, place: str) -> str | None:
    street, city, state, code = (
        _text(row, f"{part}_{place}") for part in ("street", "city", "state", "zip")
    )
    return ", ".join(filter(None, (street, city, f"{state} {code}".strip()))) or None


def _grade(row: Row, column: str) -> int | None:
    """A grade. Here -1 is a real value and means prekindergarten."""
    value = row.get(column)
    return int(value) if isinstance(value, int | float) and value >= -1 else None


def _grades(row: Row) -> str | None:
    low, high = _grade(row, "lowest_grade_offered"), _grade(row, "highest_grade_offered")
    if low is None or high is None:
        return None
    names = [_GRADE_NAMES.get(grade, str(grade)) for grade in (low, high)]
    return names[0] if low == high else " to ".join(names)


def _offers(row: Row, grade: int) -> bool:
    low, high = _grade(row, "lowest_grade_offered"), _grade(row, "highest_grade_offered")
    return low is not None and high is not None and low <= grade <= high <= 13


def _ratio(part: int | float | None, whole: int | float | None) -> float | None:
    return round(part / whole, 1) if part is not None and whole else None


def _percent(part: int | float | None, whole: int | float | None) -> float | None:
    return round(100 * part / whole, 1) if part is not None and whole else None


def _total(rows: Iterable[Row], column: str) -> int | float | None:
    values = [value for row in rows if (value := _number(row.get(column))) is not None]
    return round(sum(values), 1) if values else None


def _between(value: int | float | None, low: float | None, high: float | None) -> bool:
    if low is None and high is None:
        return True
    return value is not None and (low is None or value >= low) and (high is None or value <= high)


# Options


def _state(value: str | None) -> str | None:
    if value is None:
        return None
    plain = " ".join(re.findall(r"[a-z]+", value.casefold().replace(".", "")))
    code = _STATES.get(plain, plain.upper())
    if code not in _FIPS:
        raise ValueError("Use a US state or territory such as Ohio, OH or PR")
    return code


def _some_letters(value: str | None) -> str | None:
    if value is not None and not _place_key(value):
        raise ValueError("Use at least one letter or number of the name")
    return value


Grade = Literal["PK", "K", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"]


def _name_field(description: str) -> Any:
    return Field(default=None, min_length=2, max_length=120, description=description)


def _bound(description: str, most: int = 1_000_000) -> Any:
    return Field(default=None, ge=0, le=most, description=description)


class _Place(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None, min_length=2, max_length=30, description="State, such as Ohio or OH."
    )
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="City, such as St. Louis."
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="County, such as Travis or Travis County, or its 5-digit FIPS code.",
    )
    zip: str | None = Field(
        default=None, pattern=r"^\d{3,5}$", description="ZIP code, or its first 3 or 4 digits."
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=30_000, description="Rows to skip, for paging.")

    @model_validator(mode="before")
    @classmethod
    def split_state(cls, data: object) -> object:
        """Read Austin, TX as a city and a state."""
        if not isinstance(data, dict):
            return data
        for key in ("city", "county"):
            place, comma, state = str(data.get(key) or "").rpartition(",")
            if comma and state.strip():
                if data.get("state") and _state(str(data["state"])) != _state(state):
                    raise ValueError(f"{key} and state name two different states")
                data = {**data, key: place, "state": state.strip()}
        return data

    _known_state = field_validator("state")(_state)
    _letters = field_validator("city", "county")(_some_letters)


class DistrictSearch(_Place):
    name: str | None = _name_field(
        "Words in the district name, such as Houston ISD. Type it in full, because short names "
        "such as LAUSD are not in this source. New York City is split into 32 geographic "
        f"districts, and its money is under NYC Chancellor's Office, ID {_NYC_OFFICE}."
    )
    district_type: DistrictType | None = Field(
        default=None,
        description=(
            "regular covers local public districts. charter covers charter operators that count as "
            "their own district. service_agency covers regional agencies. Leave it out for all."
        ),
    )
    grade: Grade | None = Field(default=None, description="Only districts that teach this grade.")
    min_students: int | None = _bound("At least this many students.")
    max_students: int | None = _bound("At most this many students.")
    min_child_poverty_percent: float | None = _bound(
        "At least this share of residents aged 5 to 17 in poverty. Charter operators have no such "
        "figure and are left out.",
        100,
    )
    min_english_learners: int | None = _bound(
        "At least this many students who learn English. California, Illinois, New York and Texas "
        "have a count of their own for the newest school year. Other states use the federal count "
        "of 2023-24. Each row names its year."
    )
    sort_by: DistrictOrder = Field(
        default="students",
        description=(
            "Largest first. The spending, debt and revenue choices need a state and add those "
            "figures to each row. Their first read of a large state can take 30 seconds."
        ),
    )
    include_closed: bool = Field(
        default=False, description="Also districts that closed or have not opened yet."
    )

    _name_letters = field_validator("name")(_some_letters)

    @property
    def by_money(self) -> bool:
        return self.sort_by in _MONEY or self.sort_by == "spending_per_student"

    @property
    def by_learners(self) -> bool:
        return self.min_english_learners is not None or self.sort_by == "english_learners"

    @model_validator(mode="after")
    def check(self) -> DistrictSearch:
        if self.by_money and not self.state:
            raise ValueError(f"sort_by {self.sort_by} needs a state")
        return self


class DistrictGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    district_id: str = Field(
        pattern=r"^\d{6,7}$",
        description="The 7-digit NCES district ID (LEAID). districts.search returns it.",
    )
    trend_years: int = Field(
        default=6, ge=1, le=15, description="School years in the enrollment and staff trend."
    )


class SchoolSearch(_Place):
    name: str | None = _name_field("Words in the school name, such as Lincoln High.")
    school_id: str | None = Field(
        default=None, pattern=r"^\d{11,12}$", description="The 12-digit NCES school ID."
    )
    district: str | None = _name_field(
        "The 7-digit NCES district ID, or the district name together with a state."
    )
    level: SchoolLevel | None = Field(
        default=None,
        description=(
            "high includes secondary schools with grades 7 to 12. other covers mixed spans such as "
            "K to 12, so use grade to find every school that teaches a grade."
        ),
    )
    grade: Grade | None = Field(default=None, description="Only schools that teach this grade.")
    school_type: SchoolType | None = Field(default=None, description="Kind of school.")
    charter: bool | None = Field(default=None, description="Only charter schools, or none.")
    min_students: int | None = _bound("At least this many students.")
    max_students: int | None = _bound("At most this many students.")
    min_low_income_percent: float | None = _bound(
        "At least this share of students who qualify for free or reduced-price lunch. Where a "
        "school publishes only students on other aid, that share is used. It counts fewer, so a "
        "lower limit finds more.",
        100,
    )
    include_closed: bool = Field(
        default=False, description="Also schools that closed or have not opened yet."
    )
    include_details: bool = Field(
        default=False,
        description=(
            "Add internet, student devices, nurses, counselors, security guards, Title I status "
            "and magnet of each school from older files. The first read of a large state can take "
            "15 seconds."
        ),
    )

    _name_letters = field_validator("name", "district")(_some_letters)

    @property
    def district_id(self) -> str | None:
        known = self.district is not None and re.fullmatch(r"\d{6,7}", self.district)
        return str(self.district).zfill(7) if known else None

    @model_validator(mode="after")
    def check(self) -> SchoolSearch:
        if not (self.state or self.school_id or self.district_id):
            raise ValueError("Give a state, a school_id or a 7-digit district ID")
        return self


class CollegeSearch(_Place):
    name: str | None = _name_field("Words in the college name, or a short name such as UCLA.")
    college_id: str | None = Field(
        default=None, pattern=r"^\d{6}$", description="The 6-digit IPEDS unit ID."
    )
    program: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description=(
            "What the college teaches, such as pilot, welding or registered nursing, or a 6-digit "
            "CIP code such as 490102. Colleges with the most graduates in it come first. The word "
            "pilot also finds the pilot degrees that the FAA accepts and that a college reports "
            "under aeronautics in general."
        ),
    )
    control: Literal["public", "nonprofit", "for_profit"] | None = Field(
        default=None, description="Who runs the college."
    )
    length: Literal["four_year", "two_year", "less_than_two_year"] | None = Field(
        default=None,
        description="Longest program. less_than_two_year covers trade and beauty schools.",
    )
    size: (
        Literal["under_1000", "1000_to_4999", "5000_to_9999", "10000_to_19999", "20000_and_more"]
        | None
    ) = Field(default=None, description="Students, in the size classes of the publisher.")
    min_tuition: int | None = _bound(
        "Undergraduate in-state tuition and fees for a year, in dollars.", 200_000
    )
    max_tuition: int | None = _bound(
        "Undergraduate in-state tuition and fees for a year, in dollars.", 200_000
    )
    historically_black: bool | None = Field(
        default=None, description="Only historically Black colleges, or none."
    )
    include_closed: bool = Field(default=False, description="Also colleges that closed.")

    _name_letters = field_validator("name")(_some_letters)


# Reading


@dataclass(slots=True)
class _Call:
    """What one call learned about the source, and what it has to say."""

    years: dict[str, int]
    version: str = ""
    notes: list[str] = field(default_factory=list)
    urls: list[str] = field(default_factory=list)
    partial: bool = False

    def credit(self, *files: str) -> str:
        """The citation the publisher asks for."""
        today = datetime.now(UTC)
        version = f" (Version {self.version})" if self.version else ""
        return (
            f"{', '.join(files)}, Education Data Portal{version}, Urban Institute, accessed "
            f"{today:%B} {today.day}, {today.year}, {_DOCUMENTATION}, made available under the ODC "
            "Attribution License."
        )


@dataclass(frozen=True, slots=True)
class _Table:
    rows: list[Row]
    year: int


_NOTE = (
    "A field without a value is left out. It was not reported, does not apply or was hidden for "
    "privacy. "
)
_PUBLIC_NOTE = (
    "Only public schools are in this source, so private schools are missing. It publishes no "
    "website, email or superintendent for a district or a school. "
)


class SchoolsAdapter(SourceAdapter):
    provider_id = "us-schools"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._learner_files = LearnerFiles(settings, http)
        self._pilot_degrees = PilotDegrees(settings, http)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"districts.search", "districts.get", "schools.search", "colleges.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US Schools and Colleges",
            description=(
                "Find public school districts, public schools and colleges in the United States "
                "with phone, address, size, staff, spending and low-income share, from federal "
                "files joined by the Urban Institute."
            ),
            homepage=_DOCUMENTATION,
            license="ODC-By 1.0 (https://opendatacommons.org/licenses/by/1-0/)",
            attribution=(
                f"{_CCD}, {_CRDC}, {_IPEDS} and {_SAIPE}, via Education Data Portal, Urban "
                "Institute, under ODC Attribution License"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="districts.search",
                    summary=(
                        "Which school districts in this state, county or city have the most "
                        "students, English learners or poor children, or spend the most on buses, "
                        "food, technology "
                        "or construction, and what is their phone and address?"
                    ),
                    input_model=DistrictSearch,
                ),
                CapabilityDescriptor(
                    id="districts.get",
                    summary=(
                        "How much does this school district spend and on what, how much revenue "
                        "and debt does it have, how many teachers and other staff, and is "
                        "enrollment growing or shrinking?"
                    ),
                    input_model=DistrictGet,
                ),
                CapabilityDescriptor(
                    id="schools.search",
                    summary=(
                        "Which public or charter schools are in this district, city or county, how "
                        "many students and teachers does each have, what is its phone and "
                        "address, and how many students get free lunch?"
                    ),
                    input_model=SchoolSearch,
                ),
                CapabilityDescriptor(
                    id="colleges.search",
                    summary=(
                        "Which colleges, universities and trade schools are in this state or "
                        "city or teach this program, who is the president, and what are their "
                        "phone, website, enrollment, tuition and budget?"
                    ),
                    input_model=CollegeSearch,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        call = await self._start()
        if capability_id == "districts.search" and isinstance(options, DistrictSearch):
            return await self._districts(options, call)
        if capability_id == "districts.get" and isinstance(options, DistrictGet):
            return await self._district(options, call)
        if capability_id == "schools.search" and isinstance(options, SchoolSearch):
            return await self._schools(options, call)
        if capability_id == "colleges.search" and isinstance(options, CollegeSearch):
            return await self._colleges(options, call)
        raise UpstreamError(f"{self.provider_id} has no {capability_id}")

    async def _page(
        self, path: str, params: Mapping[str, str | int], seconds: float = _MAIN_SECONDS
    ) -> tuple[list[Row], int]:
        result = await self._http.get(
            _API + path,
            params=params,
            # The server keeps one copy per cookie, so a cookie would make it build the file again.
            headers={"Cookie": ""},
            allowed_hosts=ALLOWED_HOSTS,
            timeout_seconds=seconds,
            max_bytes=_MAX_BYTES,
        )
        ensure_success(result, provider=self.provider_id)
        reply = as_object(await asyncio.to_thread(result.json))
        rows = [as_object(row) for row in as_list(reply.get("results"))]
        count = _number(reply.get("count"))
        if count is None:
            raise UpstreamError("The source sent rows without saying how many there are")
        return rows, int(count)

    async def _read(self, path: str, params: Mapping[str, str | int]) -> list[Row]:
        """Every row, in pages of 10,000."""
        rows, count = await self._page(path, params)
        more = range(2, math.ceil(count / _PAGE_ROWS) + 1) if rows else ()
        pages = await asyncio.gather(*(self._page(path, {**params, "page": n}) for n in more))
        rows += [row for page, _ in pages for row in page]
        if len(rows) != count:
            raise UpstreamError(f"The source counts {count:,} rows and sent {len(rows):,}")
        return rows

    async def _start(self) -> _Call:
        """The newest year of every file, and the version of the portal that the credit names."""
        (files, _), changes = await asyncio.gather(
            self._page("api-endpoints/", {}, _INDEX_SECONDS),
            if_read(self._page("api-changes/", {}, _INDEX_SECONDS)),  # Only for the credit.
        )
        years = {}
        for file in files:
            listed = re.findall(r"\b(?:19|20)\d\d\b", _text(file, "years_available"))
            if listed:
                years[_text(file, "endpoint_url").removeprefix("/api/v1/")] = max(map(int, listed))
        if changes is None:
            note = "The version of the source could not be read, so the credit leaves it out. "
            return _Call(years, notes=[note])
        newest = max(changes[0], key=lambda change: _number(change.get("order")) or 0, default={})
        return _Call(years, _text(newest, "version"))

    async def _newest(
        self, call: _Call, file: str, params: Mapping[str, str | int], last: int | None = None
    ) -> _Table:
        """The newest year with rows. A place or an ID can be missing from the newest file."""
        newest = last or call.years.get(file)
        if newest is None:
            raise UpstreamError(f"The source no longer lists the file {file}")
        for year in (newest, newest - 1):
            path = file.format(year=year, level_of_study=99)
            rows = await self._read(path, params)
            if rows:
                if missing := [name for name in _NEEDED.get(file, ()) if name not in rows[0]]:
                    raise UpstreamError(f"The source changed the file {path}. Missing: {missing}")
                call.urls.append(_link(path, params))
                return _Table(rows, year)
        return _Table([], newest)

    async def _main(self, read: Awaitable[_T]) -> _T:
        try:
            async with asyncio.timeout(_MAIN_SECONDS):
                return await read
        except TimeoutError as exc:
            raise UpstreamError(
                "The source needs more than a minute for this file. Ask again in a few minutes, "
                "because it keeps the answer once it is built"
            ) from exc

    async def _soon(self, call: _Call, read: Awaitable[_T]) -> _T | None:
        """A file that may fail without losing the answer."""
        try:
            async with asyncio.timeout(_EXTRA_SECONDS):
                return await read
        except (TimeoutError, UpstreamError):
            call.partial = True
            return None

    async def _extra(self, call: _Call, what: str, read: Awaitable[_Table]) -> _Table | None:
        table = await self._soon(call, read)
        if table is None:
            call.notes.append(
                f"The file with {what} did not answer in time, so it is missing here. Ask again in "
                "a minute. "
            )
        return table

    def _list(
        self,
        key: str,
        found: Sequence[Facts],
        total: int,
        options: _Place,
        call: _Call,
        credit: str,
    ) -> AdapterResult:
        end = options.offset + len(found)
        if not found and total:
            call.notes.insert(0, f"The offset is past the last of {total:,} matches. ")
        data: Facts = {
            key: [*found],
            "count": len(found),
            "total": total,
            "note": "".join(call.notes) + _NOTE,
        }
        return AdapterResult(
            data=data,
            primitives=[self._organization(facts, key) for facts in found],
            source_urls=list(dict.fromkeys(call.urls)) or [_DOCUMENTATION],
            page=Page(total=total, next_cursor=str(end) if found and end < total else None),
            attribution=credit,
            cache_ttl_seconds=0 if call.partial else _CACHE_SECONDS,
            partial=call.partial,
        )

    def _organization(self, facts: Facts, kind: str) -> Organization:
        ids = {"districts": "district_id", "schools": "school_id", "colleges": "college_id"}
        number = str(facts[ids[kind]])
        name = str(facts.get("name") or number)
        label = {"districts": "district_type", "schools": "level", "colleges": "type"}[kind]
        parts = [facts.get(part) for part in (label, "address", "phone")]
        students = facts.get("students")
        if isinstance(students, int):
            parts.insert(1, f"{students:,} students")
        place = cast("str | None", facts.get("address"))
        return Organization(
            id=f"{self.provider_id}:{kind}:{number}",
            provider=self.provider_id,
            title=name,
            summary=". ".join(str(part) for part in parts if part) or None,
            name=name,
            website=cast("str | None", facts.get("website")),
            headquarters=place,
            location=place,
            jurisdiction=cast("str | None", facts.get("state")),
            industry="Education",
            url=str(facts["record_url"]),
            identifiers={f"nces_{ids[kind]}": number},
            attributes=facts,
        )

    # districts

    async def _learners_in(self, call: _Call, state: str | None) -> LearnerFile | None:
        """The newest file of English learners for one state, or for the whole country."""
        if state in LearnerFiles.STATES:
            try:
                return await self._learner_files.state(state)
            except UpstreamError:
                call.partial = True
                call.notes.append(
                    f"The file of English learners that {state} publishes could not be read, so "
                    "this uses the older federal count. "
                )
        try:
            return await self._learner_files.federal()
        except UpstreamError:
            call.partial = True
            call.notes.append(
                "The newest federal count of English learners could not be read, so this uses "
                f"{_school_year(_LEARNERS_YEAR)}. "
            )
            return None

    async def _learner_counts(self, call: _Call, state: str | None) -> list[LearnerFile]:
        """The state's own file first, with the federal one beside it to compare the years."""
        files = [await self._learners_in(call, state)]
        if state:
            files.append(await self._learners_in(call, None))
        return [*{file.url: file for file in files if file}.values()]

    async def _districts(self, options: DistrictSearch, call: _Call) -> AdapterResult:
        scope = {"fips": _FIPS[options.state]} if options.state else {}
        need_poverty = (
            options.min_child_poverty_percent is not None or options.sort_by == "child_poverty"
        )
        poverty_read = self._newest(call, POVERTY, scope)
        table, poverty, money, counted = await asyncio.gather(
            self._main(self._newest(call, DISTRICTS, scope)),
            self._main(poverty_read)
            if need_poverty
            else self._extra(call, "child poverty", poverty_read),
            self._main(self._newest(call, FINANCE, scope)) if options.by_money else _nothing(),
            self._learners_in(call, options.state) if options.by_learners else _nothing(),
        )
        learners = (
            await self._main(self._newest(call, DISTRICTS, scope, _LEARNERS_YEAR))
            if options.by_learners and not counted
            else None
        )
        if counted:
            call.urls.append(counted.url)
        if learners and any(_number(row.get(_LEARNERS)) is not None for row in table.rows):
            learners = table
        taught = _by(learners.rows if learners else [], "leaid")
        poor = {_text(row, "leaid").zfill(7): row for row in (poverty.rows if poverty else [])}
        costs = _by(money.rows if money else [], "leaid")
        rows, ranks = await asyncio.to_thread(
            _pick, table.rows, options, call.notes, ["lea_name"], _DISTRICT_WORDS
        )
        types = _DISTRICT_TYPES[options.district_type] if options.district_type else None
        grade = _GRADES[options.grade] if options.grade else None

        def poverty_of(row: Row) -> float | None:
            return _poverty_percent(poor.get(_text(row, "leaid")))

        def learners_of(row: Row) -> float | None:
            if counted:
                one = _counted(counted, row)
                return one.learners if one else None
            return _number(taught.get(_text(row, "leaid"), {}).get(_LEARNERS))

        def fits(row: Row) -> bool:
            return (
                bool(_text(row, "lea_name"))
                and (types is None or _code(row, "agency_type") in types)
                and (grade is None or _offers(row, grade))
                and _between(
                    _number(row.get("enrollment")), options.min_students, options.max_students
                )
            )

        def order(row: Row) -> float | None:
            if options.sort_by == "students":
                return _number(row.get("enrollment"))
            if options.sort_by == "child_poverty":
                return poverty_of(row)
            if options.sort_by == "english_learners":
                return learners_of(row)
            cost = costs.get(_text(row, "leaid"), {})
            if options.sort_by == "spending_per_student":
                return _per_student(cost)
            return _number(cost.get(_MONEY[options.sort_by]))

        rows = [row for row in rows if fits(row)]
        if not options.include_closed:
            rows = _open(rows, "boundary_change_indicator", _CLOSED, "districts", options, call)
        kept = [
            row
            for row in rows
            if _between(poverty_of(row), options.min_child_poverty_percent, None)
        ]
        if options.min_child_poverty_percent is not None:
            blank = sum(poverty_of(row) is None for row in rows)
            call.notes.append(f"{blank:,} districts without a poverty estimate were left out. ")
        if options.min_english_learners is not None:
            blank = sum(learners_of(row) is None for row in kept)
            call.notes.append(f"{blank:,} districts without a count of them were left out. ")
            kept = [r for r in kept if _between(learners_of(r), options.min_english_learners, None)]
        kept = _sorted(kept, order, ranks, "lea_name")
        found = []
        for row in kept[options.offset : options.offset + options.limit]:
            key = _text(row, "leaid")
            facts = _district(row, table.year)
            if poverty and key in poor:
                facts["child_poverty"] = _poverty(poor[key], poverty.year)
            if counted and (one := _counted(counted, row)):
                facts |= _learner_facts(one, counted)
            elif learners:
                facts |= _learners(taught.get(key, {}), learners.year)
            if money and (paid := _ranked_money(costs.get(key, {}), money.year)):
                facts["finance"] = paid
            found.append(facts)
        notes = call.notes
        if not kept:
            notes.append(
                "No district fits. Drop a filter. A district is listed at the city and county of "
                "its office. "
            )
        elif options.sort_by != "students":
            blank = sum(order(row) in ((None, 0) if money else (None,)) for row in kept)
            if blank == len(kept):
                notes.insert(
                    0,
                    f"None of these districts has a figure for {options.sort_by}, so this is not a "
                    "ranking by it. The district with the most students comes first. ",
                )
            elif blank and money:
                notes.append(
                    f"{blank:,} of {len(kept):,} districts report zero or nothing for "
                    f"{options.sort_by} and come last. Some states do not report every category. "
                )
            elif blank:
                what = "count" if options.sort_by == "english_learners" else "poverty estimate"
                notes.append(f"{blank:,} of {len(kept):,} have no {what} and come last. ")
        if money and kept:
            notes.append(
                f"Money is from {_school_year(money.year)}, the newest year here. A category under "
                "zero_or_not_reported can be a true zero or one that the state does not report. "
            )
        if counted and kept:
            notes.append(
                f"English learners are from {_school_year(counted.year)}, {counted.note}. Source: "
                f"{counted.source}. "
            )
        elif learners and kept:
            notes.append(
                f"English learners are from {_school_year(learners.year)}, the newest year with a "
                "count. "
            )
        if any(_is_new_york_city(facts) for facts in found):
            notes.append(_NYC_NOTE)
        notes += [
            f"Students and staff are from {_school_year(table.year)}. ",
            "Call districts.get for English learners, spending, debt and trends. ",
            _PUBLIC_NOTE,
        ]
        files = [_CCD, *([_SAIPE] if poverty else [])]
        return self._list("districts", found, len(kept), options, call, call.credit(*files))

    async def _district(self, options: DistrictGet, call: _Call) -> AdapterResult:
        key = options.district_id.zfill(7)
        only = {"leaid": key}
        newest = call.years.get(DISTRICTS)
        if newest is None:
            raise UpstreamError(f"The source no longer lists the file {DISTRICTS}")
        years = range(newest, newest - options.trend_years, -1)
        trend_read = asyncio.gather(
            self._main(self._read(DISTRICTS.format(year=newest), only)),
            asyncio.gather(
                *(
                    self._soon(call, self._read(DISTRICTS.format(year=year), only))
                    for year in years[1:]
                )
            ),
        )
        state = next((s for s in LearnerFiles.STATES if _FIPS[s] == int(key[:2])), None)
        others = asyncio.gather(
            self._extra(call, "spending", self._newest(call, FINANCE, only)),
            self._extra(call, "child poverty", self._poverty_of(call, key)),
            self._extra(call, "schools", self._newest(call, SCHOOLS, only)),
            self._extra(call, "internet and devices", self._newest(call, INTERNET, only)),
            self._extra(call, "nurses and guards", self._newest(call, SUPPORT, only)),
        )
        (current, older), rest, counts = await asyncio.gather(
            trend_read, others, self._learner_counts(call, state)
        )
        money, poverty, schools, internet, support = rest
        known = [
            (year, rows[0]) for year, rows in zip(years, [current, *older], strict=True) if rows
        ]
        late = ", ".join(
            _school_year(year) for year, rows in zip(years[1:], older, strict=True) if rows is None
        )
        if late:
            call.notes.append(
                f"The trend misses {late}, because the source did not answer in time. Ask again in "
                "a minute. "
            )
        if not known and late:
            raise UpstreamError(
                f"{_school_year(newest)} has no district {key}, and the source did not answer in "
                f"time for {late}. Ask again in a minute"
            )
        if not known:
            raise ResourceNotFound(
                f"No district has the ID {key} in {_school_year(years[-1])} to "
                f"{_school_year(newest)}. Find the ID with districts.search"
            )
        year, row = known[0]
        call.urls.insert(0, _link(DISTRICTS.format(year=year), only))
        notes = call.notes
        facts = _district(row, year)
        if year != newest:
            notes.append(
                f"This district was last listed in {_school_year(year)}. It closed, merged or got "
                "a new ID. "
            )
        dated = {
            file.url: (_learner_facts(one, file), file)
            for file in counts
            if (one := _counted(file, row)) and one.learners is not None
        }
        older_count = next(
            (
                _learners(one, when)
                for when, one in known
                if _number(one.get(_LEARNERS)) is not None
            ),
            None,
        )
        by_year = [*(found for found, _ in dated.values()), *([older_count] if older_count else [])]
        if by_year:
            facts |= by_year[0]
            facts["earlier_english_language_learners"] = [*by_year[1:]]
            call.urls += [*dated]
        facts["trend"] = [_trend(one, when) for when, one in known]
        first, last = (_number(one.get("enrollment")) for one in (known[-1][1], known[0][1]))
        if len(known) > 1 and first and last is not None:
            facts["enrollment_change_percent"] = round(100 * (last - first) / first, 1)
            facts["enrollment_change_since"] = _school_year(known[-1][0])
        if _is_new_york_city(facts):
            notes.append(_NYC_NOTE)
        if money and money.rows and (paid := _finance(money.rows[0], money.year)):
            facts["finance"] = paid
            notes.append(
                f"Money is from {_school_year(money.year)}, the newest year here. A category under "
                "zero_or_not_reported can be a true zero or one that the state does not report. "
                "Current spending leaves out construction, equipment and debt. "
            )
        elif money:
            notes.append("The finance file has no figures for this district. ")
        if poverty and poverty.rows:
            facts["child_poverty"] = _poverty(poverty.rows[0], poverty.year)
        elif poverty:
            notes.append(
                "The Census Bureau lists no child poverty under this ID. It covers only districts "
                "with a territory of their own. "
            )
        if schools and schools.rows:
            facts["schools"] = _school_summary(schools.rows, schools.year, notes)
            notes.append("List its schools with schools.search and this ID as district. ")
        if internet and internet.rows:
            facts["technology"] = _technology(internet.rows, internet.year)
        if support and support.rows:
            facts["support_staff"] = {
                "school_year": _school_year(support.year),
                "schools_reporting": len(support.rows),
                **_filled(
                    {n: _total(support.rows, c) for c, n in _FIELDS["support_staff"].items()}
                ),
            }
        notes += [
            "Staff are counted in full-time jobs. Bus, kitchen and building workers are all under "
            "other_support_staff. ",
            _PUBLIC_NOTE,
            _NOTE,
        ]
        return AdapterResult(
            data={"district": facts, "note": "".join(notes)},
            primitives=[self._organization(facts, "districts")],
            source_urls=list(dict.fromkeys(call.urls)),
            attribution=call.credit(_CCD, _CRDC, _SAIPE),
            cache_ttl_seconds=0 if call.partial else _CACHE_SECONDS,
            partial=call.partial,
        )

    async def _poverty_of(self, call: _Call, key: str) -> _Table:
        """The poverty file drops the first zero of an ID."""
        table = await self._newest(call, POVERTY, {"leaid": key.lstrip("0")})
        if table.rows or key[0] != "0":
            return table
        return await self._newest(call, POVERTY, {"leaid": key})

    # schools

    async def _schools(self, options: SchoolSearch, call: _Call) -> AdapterResult:
        scope: dict[str, str | int]
        if options.school_id:
            scope = {"ncessch": options.school_id.zfill(12)}
        elif options.district_id:
            scope = {"leaid": options.district_id}
        else:
            scope = {"fips": _FIPS[options.state or ""]}
        table = await self._main(self._newest(call, SCHOOLS, scope))
        notes = call.notes
        rows = _with_ids(table.rows, options.state, options.district_id, notes)
        placed = table.year
        if rows and not any(_text(row, "county_code") for row in rows):
            placed = table.year - 1
            before = await self._main(self._read(SCHOOLS.format(year=placed), scope))
            old = _by(before, "ncessch")
            for row in rows:
                row |= {c: old.get(_text(row, "ncessch"), {}).get(c) for c in _LOCATION}
        if rows:
            state = {"fips": _code(rows[0], "fips") or 0}
            districts = await self._extra(
                call, "county names", self._newest(call, DISTRICTS, state)
            )
            names = dict(_MORE_COUNTIES)
            for one in districts.rows if districts else []:
                names[_text(one, "county_code").zfill(5)] = _text(one, "county_name")
            for row in rows:
                row["county_name"] = names.get(_text(row, "county_code").zfill(5))
        if options.district and not options.district_id:
            near, note = _named(rows, options.district, ["lea_name"], _DISTRICT_WORDS)
            notes += [note] if note else []
            best = min((rank for rank, _ in near), default=0)
            rows = [row for rank, row in near if rank == best]
            chosen = sorted({_text(row, "lea_name") for row in rows})
            if len(chosen) > 1:
                notes.append(f"The district name fits {len(chosen)}: {', '.join(chosen[:8])}. ")
        rows, ranks = await asyncio.to_thread(
            _pick, rows, options, notes, ["school_name"], _SCHOOL_WORDS
        )
        levels = _SCHOOL_LEVELS[options.level] if options.level else None
        types = _SCHOOL_TYPES[options.school_type] if options.school_type else None
        grade = _GRADES[options.grade] if options.grade else None

        def fits(row: Row) -> bool:
            return (
                (levels is None or _code(row, "school_level") in levels)
                and (types is None or _code(row, "school_type") in types)
                and (grade is None or _offers(row, grade))
                and (options.charter is None or options.charter == (_code(row, "charter") == 1))
                and _between(
                    _number(row.get("enrollment")), options.min_students, options.max_students
                )
            )

        kept = [row for row in rows if fits(row)]
        if not (options.include_closed or options.school_id):
            kept = _open(kept, "school_status", _CLOSED, "schools", options, call)
        if options.min_low_income_percent is not None:
            bases = Counter(_low_income(row)[1] for row in kept)
            if blank := bases[None]:
                notes.append(f"{blank:,} schools without a count of poor students were left out. ")
            if fewer := bases[_OTHER_AID]:
                notes.append(
                    f"{fewer:,} of the {len(kept):,} schools publish only {_OTHER_AID}, so a lower "
                    "limit finds more of them. "
                )
            kept = [
                row
                for row in kept
                if _between(_low_income(row)[0], options.min_low_income_percent, None)
            ]
        kept = _sorted(kept, lambda row: _number(row.get("enrollment")), ranks, "school_name")
        shown = kept[options.offset : options.offset + options.limit]
        found = [_school(row, table.year, placed) for row in shown]
        if options.include_details and shown:
            await self._survey(call, scope, found)
        elif shown and not any(facts.get("title_i_status") for facts in found):
            notes.append(
                f"Title I status and magnet were last published for {_school_year(_TITLE_I_YEAR)}. "
                "Set include_details to add them. "
            )
        if not kept:
            notes.append("No public school fits. Drop a filter or check the spelling. ")
        if options.district_id == _NYC_OFFICE:
            notes.append(_NYC_NOTE)
        notes += [
            f"Students, teachers and meals are from {_school_year(table.year)}. ",
            "Low-income shares are rough where a whole school eats free, and can pass 100 where "
            "more students eat than are enrolled. ",
            _PUBLIC_NOTE,
        ]
        if placed != table.year:
            notes.append(
                f"County and map position are from {_school_year(placed)}, so a newer school has "
                "none. "
            )
        files = [_CCD, *([_CRDC] if options.include_details else [])]
        return self._list("schools", found, len(kept), options, call, call.credit(*files))

    async def _survey(
        self, call: _Call, scope: Mapping[str, str | int], found: Sequence[Facts]
    ) -> None:
        """Add the internet, devices, support staff and Title I status of each school."""
        parts = (
            ("internet and devices", INTERNET, "technology", None),
            ("nurses and guards", SUPPORT, "support_staff", None),
            ("Title I status", SCHOOLS, "title_i_and_magnet", _TITLE_I_YEAR),
        )
        tables = await asyncio.gather(
            *(
                self._extra(call, what, self._newest(call, file, scope, last))
                for what, file, _, last in parts
            )
        )
        for (_, _, group, _), table in zip(parts, tables, strict=True):
            if table is None:
                continue
            rows = _by(table.rows, "ncessch")
            for facts in found:
                if answers := _facts(rows.get(str(facts["school_id"]), {}), _FIELDS[group]):
                    facts[group] = {"school_year": _school_year(table.year), **answers}

    # colleges

    async def _colleges(self, options: CollegeSearch, call: _Call) -> AdapterResult:
        scope: dict[str, str | int] = {}
        if options.college_id:
            scope = {"unitid": options.college_id}
        elif options.state:
            scope = {"fips": _FIPS[options.state]}
        table = await self._main(self._newest(call, COLLEGES, scope))
        for row in table.rows:
            row |= {
                "city_location": row.get("city"),
                "zip_location": row.get("zip"),
                "county_code": row.get("county_fips"),
            }
        rows = _with_ids(table.rows, options.state, None, call.notes)
        rows, ranks = await asyncio.to_thread(
            _pick, rows, options, call.notes, ["inst_name", "inst_alias"], frozenset()
        )
        notes = call.notes
        graduates: dict[str, Facts] = {}
        if options.program:
            pilots = bool(_PILOT_ASKED.search(options.program)) and not re.search(
                r"attendant|boat|ship|harbou?r|maritime|engineer", options.program, re.IGNORECASE
            )
            programs = [*_PILOT_CODES, _AVIATION_CODE] if pilots else _programs(options.program)
            asked: dict[str, str | int] = {
                "cipcode_6digit": ",".join(programs),
                "race": 99,
                "sex": 99,
            }
            awards = await self._main(self._newest(call, PROGRAMS, {**scope, **asked}))
            graduates = _graduates(awards)
            if pilots:
                graduates = await self._pilot_colleges(call, graduates, table.rows, scope)
            rows = [row for row in rows if _text(row, "unitid") in graduates]
            notes.append(
                f"program_graduates counts the degrees and certificates of "
                f"{_school_year(awards.year)}. Many schools outside federal student aid are "
                "missing here, such as private flight and driving schools. "
            )
        lengths = _LENGTHS[options.length] if options.length else None

        def fits(row: Row) -> bool:
            return (
                options.control in (None, _named_code(_CONTROLS, row, "inst_control"))
                and (lengths is None or _code(row, "institution_level") in lengths)
                and options.size in (None, _named_code(_SIZES, row, "inst_size"))
                and (
                    options.historically_black is None
                    or options.historically_black == (_code(row, "hbcu") == 1)
                )
            )

        kept = [row for row in rows if fits(row)]
        if not (options.include_closed or options.college_id):
            kept = _open(kept, "currently_active_ipeds", (0,), "colleges", options, call)
        if options.min_tuition is not None or options.max_tuition is not None:
            prices = await self._main(
                self._newest(call, TUITION, {**scope, "level_of_study": 1, "tuition_type": 3})
            )
            price = {_text(row, "unitid"): _price(row) for row in prices.rows}
            blank = sum(price.get(_text(row, "unitid")) is None for row in kept)
            if blank:
                notes.append(
                    f"{blank:,} colleges without a yearly undergraduate tuition were left out. "
                    "Many trade schools charge by program. "
                )
            kept = [
                row
                for row in kept
                if _between(
                    price.get(_text(row, "unitid")), options.min_tuition, options.max_tuition
                )
            ]

        def size(row: Row) -> float | None:
            if options.program:
                held = graduates[_text(row, "unitid")].get("program_graduates")
                return _number(held["total"]) if isinstance(held, dict) else None
            return _code(row, "inst_size")

        kept = _sorted(kept, size, ranks, "inst_name")
        shown = kept[options.offset : options.offset + options.limit]
        found = [_college(row, table.year) for row in shown]
        short = sum(_code(row, "institution_level") in _LENGTHS["two_year"] for row in kept)
        if short and options.length is None:
            notes.append(
                f"{short:,} of the {len(kept):,} colleges are two-year colleges. Each row says so "
                "in longest_program, and length filters on it. "
            )
        for facts in found if options.program else []:
            facts |= graduates[str(facts["college_id"])]
        if found:
            await self._numbers(call, found)
        else:
            notes.append("No college fits. Drop a filter or check the spelling. ")
        notes += [
            f"The directory is from {_school_year(table.year)}, and other figures carry their own "
            f"year. The {'most graduates' if options.program else 'largest size class'} come"
            f"{'' if options.program else 's'} first. ",
            "The chief administrator can have changed since. ",
        ]
        return self._list("colleges", found, len(kept), options, call, call.credit(_IPEDS))

    async def _pilot_colleges(
        self,
        call: _Call,
        graduates: dict[str, Facts],
        rows: Sequence[Row],
        scope: Mapping[str, str | int],
    ) -> dict[str, Facts]:
        """Colleges with graduates under a pilot code, or with a degree that the FAA accepts."""
        listed: PilotList | None = None
        try:
            listed = await self._pilot_degrees.read()
        except UpstreamError:
            call.partial = True
            call.notes.append(
                "The FAA list of pilot degrees could not be read, so colleges that report their "
                "pilots under aeronautics in general are missing. "
            )
        known: dict[str, PilotCollege] = {}
        if listed:
            known, missing = match(listed.colleges, rows)
            call.urls.append(PILOT_LIST)
            missing = [
                one
                for one in missing
                if "unitid" not in scope and scope.get("fips") in (None, _FIPS.get(one.state))
            ]
            if missing:
                call.notes.append(
                    "The FAA list also names these, which have no sure match in the federal "
                    "directory: "
                    + "; ".join(f"{one.name}, {one.city}, {one.state}" for one in missing[:8])
                    + ". "
                )
        out: dict[str, Facts] = {}
        general = 0
        for unit in {**graduates, **known}:
            held = graduates.get(unit, {}).get("program_graduates")
            programs = cast("list[Facts]", held["programs"]) if isinstance(held, dict) else []
            pilot = [one for one in programs if one["cip_code"] in _PILOT_CODES]
            if not pilot and unit not in known:
                general += 1
                continue
            facts: Facts = {}
            if isinstance(held, dict):
                # A general code counts only where the FAA list shows that pilots are taught.
                mine = programs if unit in known else pilot
                total = sum(int(_number(one["graduates"]) or 0) for one in mine)
                facts["program_graduates"] = {**held, "total": total, "programs": [*mine]}
            if listed and (one := known.get(unit)):
                facts["faa_pilot_degree"] = _filled(
                    {
                        "named_for_flying": [*one.flying],
                        "all_accepted_majors": [*one.subjects],
                        "taught_in": f"{one.city}, {one.state}",
                        "list_date": listed.revised,
                    }
                )
            out[unit] = facts
        call.notes.append(
            "faa_pilot_degree lists the majors that the FAA accepts for an airline licence with "
            "fewer flight hours, as the college names them. Code 490101 is aeronautics in general, "
            "so its graduates can include people who do not fly. "
            + (
                f"{general:,} colleges that report only this code and are not on the FAA list were "
                "left out. "
                if general
                else ""
            )
        )
        return out

    async def _numbers(self, call: _Call, found: Sequence[Facts]) -> None:
        """Add enrollment, tuition, class ratio and budget to each college."""
        ids = {"unitid": ",".join(str(facts["college_id"]) for facts in found)}
        fall, tuition, ratio, budget = await asyncio.gather(
            self._extra(
                call, "enrollment", self._newest(call, FALL, {**ids, "race": 99, "sex": 99})
            ),
            self._extra(call, "tuition", self._newest(call, TUITION, ids)),
            self._extra(call, "class ratios", self._newest(call, RATIO, ids)),
            self._extra(call, "budgets", self._newest(call, COLLEGE_FINANCE, ids)),
        )
        ratios = _by(ratio.rows if ratio else [], "unitid")
        budgets = _by(budget.rows if budget else [], "unitid")
        for facts in found:
            key = str(facts["college_id"])
            if fall:
                heads = {
                    _code(r, "ftpt"): _number(r.get("enrollment_fall")) for r in _of(fall, key)
                }
                if heads:
                    facts |= _filled({"students": heads.get(99)})
                    facts["enrollment"] = _filled(
                        {
                            "school_year": _school_year(fall.year),
                            "total": heads.get(99),
                            "full_time": heads.get(1),
                            "part_time": heads.get(2),
                        }
                    )
            if ratio and key in ratios:
                share = _number(ratios[key].get("student_faculty_ratio"))
                if share is not None:
                    facts["students_per_faculty"] = share
                    facts["students_per_faculty_year"] = _school_year(ratio.year)
            if tuition and (prices := _tuition(_of(tuition, key))):
                facts["tuition"] = {"school_year": _school_year(tuition.year), "prices": prices}
            if budget and key in budgets:
                facts["finance"] = {
                    "school_year": _school_year(budget.year),
                    **_facts(budgets[key], _FIELDS["college_finance"]),
                }


def _programs(asked: str) -> list[str]:
    """Codes of the programs whose title holds every word that was asked for."""
    code = asked.replace(".", "").strip()
    if code.isdigit():
        if len(code) == 6 and code in _PROGRAM_TITLES:
            return [code]
        raise InvalidOptions(f"{asked} is no 6-digit CIP code of 2020. Use words, such as welding")
    words = re.findall(r"[a-z]+", asked.casefold())
    words = " ".join(_PROGRAM_WORDS.get(word, word) for word in words).split()
    skipped = {"and", "of", "the", "in", "for", "program", "programs", "school", "schools"}
    # Nursing, nurse and nurses share a stem.
    stems = [re.sub(r"(?:ing|ers|er|es|s|e)$", "", w) or w for w in words if w not in skipped]
    endings = r"(?:ing|ers?|es?|s|ed|ists?|or|ors)?\b"
    found = [
        code
        for code, title in _PROGRAM_TITLES.items()
        if stems and all(re.search(rf"\b{stem}{endings}", title.casefold()) for stem in stems)
    ]
    if not found or len(found) > _MOST_PROGRAMS:
        some = [f"{code} {_PROGRAM_TITLES[code]}" for code in found[:25]]
        raise InvalidOptions(
            f"{len(found)} programs fit {asked}. Add a word, or give one 6-digit CIP code"
            if found
            else f"No program title holds {asked}. Use another word or a 6-digit CIP code",
            details={"programs": [*some]},
        )
    return found


def _graduates(table: _Table) -> dict[str, Facts]:
    """Awards of each college, over every level and over first and second majors."""
    held: dict[str, dict[str, float]] = {}
    for row in table.rows:
        code = _text(row, "cipcode_6digit").zfill(6)
        if code not in _PROGRAM_TITLES or "awards_6digit" not in row:
            raise UpstreamError("The source changed its file of programs")
        one = held.setdefault(_text(row, "unitid"), {})
        one[code] = one.get(code, 0) + (_number(row["awards_6digit"]) or 0)
    return {
        unit: {
            "program_graduates": {
                "school_year": _school_year(table.year),
                "total": int(sum(counts.values())),
                "programs": [
                    {"cip_code": code, "title": _PROGRAM_TITLES[code], "graduates": int(number)}
                    for code, number in sorted(counts.items(), key=lambda item: -item[1])
                ],
            }
        }
        for unit, counts in held.items()
    }


async def _nothing() -> None:
    return None


def _link(path: str, params: Mapping[str, str | int]) -> str:
    query = "&".join(f"{name}={value}" for name, value in params.items())
    return f"{_API}{path}{'?' if query else ''}{query}"


def _by(rows: Iterable[Row], column: str) -> dict[str, Row]:
    return {_text(row, column): row for row in rows}


def _of(table: _Table, unit: str) -> list[Row]:
    return [row for row in table.rows if _text(row, "unitid") == unit]


def _named_code(names: Mapping[str, int], row: Row, column: str) -> str | None:
    code = _code(row, column)
    return next((name for name, number in names.items() if number == code), None)


def _is_new_york_city(facts: Facts) -> bool:
    name = str(facts.get("name")).upper()
    return facts["district_id"] == _NYC_OFFICE or name.startswith(
        ("NEW YORK CITY GEOGRAPHIC", "NYC SPECIAL SCHOOLS")
    )


def _with_ids(
    rows: list[Row], state: str | None, district_id: str | None, notes: list[str]
) -> list[Row]:
    """An ID finds one record, which can lie outside the state or district that was also given."""
    kept = [
        row
        for row in rows
        if (state is None or _code(row, "fips") == _FIPS[state])
        and district_id in (None, _text(row, "leaid"))
    ]
    if rows and not kept:
        notes.append("This ID belongs to another state or district than the one given. ")
    return kept


def _open(
    rows: list[Row],
    column: str,
    closed: tuple[int, ...],
    what: str,
    options: DistrictSearch | SchoolSearch | CollegeSearch,
    call: _Call,
) -> list[Row]:
    """The open ones. Someone who asks by name also hears of the closed ones."""
    kept = [row for row in rows if _code(row, column) not in closed]
    if len(kept) < len(rows) and (options.name or not kept):
        call.notes.append(
            f"Closed or not yet open {what} that also fit: {len(rows) - len(kept):,}. Set "
            "include_closed to see them. "
        )
    return kept


def _pick(
    rows: Sequence[Row],
    options: _Place,
    notes: list[str],
    names: Sequence[str],
    generic: frozenset[str],
) -> tuple[list[Row], dict[int, int]]:
    """The rows in the place with the name, and how near each name is."""
    if options.zip:
        rows = [row for row in rows if _text(row, "zip_location").startswith(options.zip)]
    if options.county:
        rows = _in_county(rows, options.county)
    if options.city:
        cities = [
            (row, {_place_key(_text(row, c)) for c in ("city_location", "city_mailing")})
            for row in rows
        ]
        key = _place_key(options.city)
        known = {city for _, both in cities for city in both}
        if key not in known and (near := get_close_matches(key, known, 1, 0.8)):
            key = near[0]
            notes.append(f"No city is spelled {options.city}. The nearest spelling was used. ")
        rows = [row for row, both in cities if key in both]
    typed = getattr(options, "name", None)
    if not typed or not rows:
        return [*rows], {}
    ranked, note = _named(rows, typed, names, generic)
    notes += [note] if note else []
    return [row for _, row in ranked], {id(row): rank for rank, row in ranked}


def _in_county(rows: Sequence[Row], typed: str) -> list[Row]:
    """Rows of a county. Richmond finds the county and the city of that name."""
    if re.fullmatch(r"\d{4,5}", typed):
        return [row for row in rows if _text(row, "county_code").zfill(5) == typed.zfill(5)]
    known = {name: name for row in rows if (name := _text(row, "county_name"))}

    def bare(name: str) -> str:
        return _place_key(_COUNTY_ENDING.sub("", name.upper()))

    names = {name for name in known if _place_key(name) == _place_key(typed)}
    names = names or {name for name in known if bare(name) == _place_key(typed)}
    names = names or {name for name in known if bare(name) == bare(typed)}
    if not names and known:
        near = get_close_matches(typed.title(), known, 5, 0.6) or sorted(known)[:10]
        raise InvalidOptions(
            f"No county here is named {typed}. Try {', '.join(near)}, or a 5-digit FIPS code"
            + (". Connecticut is listed by planning region" if "Planning" in "".join(known) else "")
        )
    return [row for row in rows if _text(row, "county_name") in names]


def _sorted(
    rows: Iterable[Row],
    size: Callable[[Row], int | float | None],
    ranks: Mapping[int, int],
    name: str,
) -> list[Row]:
    """The nearest name first, then the largest. A row without a figure comes last."""
    return sorted(
        rows,
        key=lambda row: (
            ranks.get(id(row), 0),
            -(size(row) or 0),
            -(_number(row.get("enrollment")) or 0),
            _text(row, name),
        ),
    )


# One record


def _contact(row: Row) -> Facts:
    address, mailing = _address(row, "location"), _address(row, "mailing")
    return {
        "phone": _phone(_text(row, "phone")),
        "address": address or mailing,
        "mailing_address": mailing if mailing != address else None,
        "city": _text(row, "city_location"),
        "state": _text(row, "state_location"),
        "zip": _text(row, "zip_location"),
    }


def _codes(facts: Facts) -> Facts:
    """County codes lose their first zero in some files."""
    if facts.get("county_fips") is not None:
        facts["county_fips"] = str(facts["county_fips"]).zfill(5)
    return facts


def _without_false_zeros(row: Row) -> Row:
    """No teachers beside students means that the state sent no count."""
    staff = ("teachers_total_fte", "staff_total_fte")
    empty = [c for c in staff if _number(row.get(c)) == 0 and _number(row.get("enrollment"))]
    return {**row, **dict.fromkeys(empty)}


def _district(row: Row, year: int) -> Facts:
    row = _without_false_zeros(row)
    facts = _facts(row, _FIELDS["district"])
    students = _number(row.get("enrollment"))
    return _codes(
        _filled(
            {
                "school_year": _school_year(year),
                "district_id": facts.pop("district_id"),
                "name": facts.pop("name", None),
                **_contact(row),
                "grades": _grades(row),
                "students": facts.pop("enrollment", None),
                "students_per_teacher": _ratio(students, _number(row.get("teachers_total_fte"))),
                **facts,
                "staff": _facts(row, _FIELDS["staff"]),
                "record_url": _link(DISTRICTS.format(year=year), {"leaid": _text(row, "leaid")}),
            }
        )
    )


def _learners(row: Row, year: int) -> Facts:
    """Students who learn English, with their own year and their share of that year."""
    learners, students = _number(row.get(_LEARNERS)), _number(row.get("enrollment"))
    if learners is None:
        return {}
    return _filled(
        {
            _LEARNERS: learners,
            "english_language_learners_year": _school_year(year),
            "english_language_learners_percent": (
                round(100 * learners / students, 1) if students else None
            ),
        }
    )


def _counted(file: LearnerFile, row: Row) -> Learners | None:
    """The count of one district, by its federal ID or by the code its state gives it."""
    return file.districts.get(_text(row, "leaid").zfill(7)) or file.districts.get(
        _text(row, "state_leaid")
    )


def _learner_facts(one: Learners, file: LearnerFile) -> Facts:
    if one.learners is None:
        return {}
    return _filled(
        {
            _LEARNERS: one.learners,
            "english_language_learners_year": _school_year(file.year),
            "english_language_learners_percent": (
                round(100 * one.learners / one.students, 1) if one.students else None
            ),
            "english_language_learners_source": f"{file.source}, {file.note}",
            "english_language_learners_outside_charter_schools": one.without_charters,
            "english_language_learners_schools_without_a_count": one.silent_schools or None,
        }
    )


def _trend(row: Row, year: int) -> Facts:
    row = _without_false_zeros(row)
    students, teachers = (_number(row.get(c)) for c in ("enrollment", "teachers_total_fte"))
    return _filled(
        {
            "school_year": _school_year(year),
            "students": students,
            "teachers": teachers,
            "students_per_teacher": _ratio(students, teachers),
            "all_staff": _number(row.get("staff_total_fte")),
            "school_count": _number(row.get("number_of_schools")),
        }
    )


def _per_student(cost: Row) -> int | None:
    """Current spending for each student the district pays for, in whole dollars."""
    students = _number(cost.get("enrollment_fall_responsible"))
    spent = _number(cost.get("exp_current_elsec_total"))
    return round(spent / students) if spent and students else None


def _ranked_money(row: Row, year: int) -> Facts:
    """The figures that districts.search can rank by."""
    values = {name: _number(row.get(column)) for name, column in _MONEY.items()}
    zero: list[JsonValue] = [name for name, value in values.items() if value == 0]
    paid = {name: value for name, value in values.items() if value}
    if not (paid or zero):
        return {}
    return _filled(
        {
            "school_year": _school_year(year),
            "spending_per_student": _per_student(row),
            **paid,
            "zero_or_not_reported": zero,
        }
    )


def _finance(row: Row, year: int) -> Facts:
    """Every figure of the row, or nothing when the row holds only missing codes."""
    facts: Facts = {
        "school_year": _school_year(year),
        "currency": "USD",
        "current_spending_per_student": _per_student(row),
        "students_paid_for": _number(row.get("enrollment_fall_responsible")),
    }
    zero: list[JsonValue] = []
    for group, columns in _FIELDS["finance"].items():
        values = _facts(row, columns)
        facts[group] = {name: value for name, value in values.items() if value}
        zero += [f"{group}.{name}" for name, value in values.items() if not value]
    if not (zero or any(facts[group] for group in _FIELDS["finance"])):
        return {}
    return _filled({**facts, "zero_or_not_reported": zero})


def _poverty_percent(row: Row | None) -> float | None:
    share = _number(row.get("est_population_5_17_poverty_pct")) if row else None
    return None if share is None else round(100 * share, 1)


def _poverty(row: Row, year: int) -> Facts:
    return _filled(
        {
            "year": year,
            "residents_5_to_17": _number(row.get("est_population_5_17")),
            "residents_5_to_17_in_poverty": _number(row.get("est_population_5_17_poverty")),
            "percent_in_poverty": _poverty_percent(row),
            "residents": _number(row.get("est_population_total")),
        }
    )


_OTHER_AID = "students on other aid, which counts fewer"


def _low_income(row: Row) -> tuple[float | None, str | None]:
    students = _number(row.get("enrollment"))
    meals = _percent(_number(row.get("free_or_reduced_price_lunch")), students)
    if meals is not None:
        return meals, "students who qualify for free or reduced-price lunch"
    certified = _percent(_number(row.get("direct_certification")), students)
    return certified, _OTHER_AID if certified is not None else None


def _school(row: Row, year: int, placed: int) -> Facts:
    facts = _facts(row, _FIELDS["school"])
    share, basis = _low_income(row)
    students = _number(row.get("enrollment"))
    return _codes(
        _filled(
            {
                "school_year": _school_year(year),
                "school_id": facts.pop("school_id"),
                "name": facts.pop("name", None),
                **_contact(row),
                "county": row.get("county_name"),
                "county_and_map_year": _school_year(placed) if _text(row, "county_code") else None,
                "grades": _grades(row),
                "students": facts.pop("enrollment", None),
                "students_per_teacher": _ratio(students, _number(row.get("teachers_fte"))),
                "low_income_percent": share,
                "low_income_basis": basis,
                **facts,
                "record_url": _link(SCHOOLS.format(year=year), {"ncessch": _text(row, "ncessch")}),
            }
        )
    )


def _school_summary(rows: Sequence[Row], year: int, notes: list[str]) -> Facts:
    """Counts over the open schools of a district."""
    rows = [row for row in rows if _code(row, "school_status") not in _CLOSED]
    levels = Counter(str(_published(row, "school_level") or "Not reported") for row in rows)
    facts: Facts = {
        "school_year": _school_year(year),
        "open_schools": len(rows),
        "by_level": dict(levels.most_common()),
        "charter_schools": sum(_code(row, "charter") == 1 for row in rows),
    }
    everyone = _total(rows, "enrollment") or 0
    measures = (
        ("free_or_reduced_price_lunch", "free_or_reduced_lunch", "schools_with_lunch_count"),
        ("direct_certification", "directly_certified", "schools_with_certified_count"),
    )
    for column, name, count in measures:
        counted = [
            row
            for row in rows
            if None not in (_number(row.get(column)), _number(row.get("enrollment")))
        ]
        if not counted:
            continue
        poor, heads = _total(counted, column), _total(counted, "enrollment") or 0
        facts |= {f"{name}_students": poor, count: len(counted)}
        # The poorest schools often publish only the second count, so a few schools mislead.
        if heads >= 0.9 * everyone:
            facts[f"{name}_percent"] = _percent(poor, heads)
        else:
            notes.append(
                f"Only {len(counted)} of {len(rows)} schools publish {name}_students, so there is "
                "no exact percent for the district. "
            )
            if heads >= 0.5 * everyone:
                facts[f"{name}_at_least_percent"] = _percent(poor, everyone)
    if "directly_certified_students" in facts:
        notes.append(
            "Directly certified students are on other aid such as food stamps. They are fewer than "
            "those who qualify for free or reduced-price lunch. "
        )
    elif "free_or_reduced_lunch_students" not in facts:
        notes.append("No school here publishes a count of poor students. ")
    return _filled(facts)


def _technology(rows: Sequence[Row], year: int) -> Facts:
    """How many schools of a district say yes, and their devices."""
    facts: Facts = {"school_year": _school_year(year), "schools_reporting": len(rows)}
    for column, name in _FIELDS["technology"].items():
        facts[name] = (
            sum(_code(row, column) == 1 for row in rows)
            if column in _LABELS
            else _total(rows, column)
        )
    return _filled(facts)


def _college(row: Row, year: int) -> Facts:
    facts = _facts(row, _FIELDS["college"])
    pages: Facts = {n: web_address(str(facts.pop(n))) for n in [*facts] if n.endswith("_page")}
    code, title = _text(row, "zip"), _text(row, "chief_admin_title")
    street = ", ".join(filter(None, (_text(row, "address"), _text(row, "city"))))
    aliases: list[JsonValue] = [a.strip() for a in _text(row, "inst_alias").split("|") if a.strip()]
    return _codes(
        _filled(
            {
                "school_year": _school_year(year),
                "college_id": facts.pop("college_id"),
                "name": facts.pop("name", None),
                "also_called": aliases,
                "phone": _phone(_text(row, "phone_number")),
                "longest_program": next(
                    (
                        n
                        for n, codes in _LENGTHS.items()
                        if _code(row, "institution_level") in codes
                    ),
                    None,
                ),
                "phone_label": _OWNER_LABEL if "OWNER" in title.upper() else None,
                **facts,
                **site_fields(_text(row, "url_school")),
                "address": f"{street}, {_text(row, 'state_abbr')} {code}".strip(" ,"),
                "pages": pages,
                "record_url": _link(COLLEGES.format(year=year), {"unitid": _text(row, "unitid")}),
            }
        )
    )


def _price(row: Row) -> int | float | None:
    """The published yearly price, or the average one where no price is published."""
    published = _number(row.get("tuition_fees_published"))
    return published if published is not None else _number(row.get("tuition_fees_ft"))


def _tuition(rows: Iterable[Row]) -> list[JsonValue]:
    """Prices by level. Equal prices for several kinds of resident become one line."""
    lines: list[Facts] = []
    for row in sorted(
        rows, key=lambda r: (_code(r, "level_of_study") or 9, _code(r, "tuition_type") or 9)
    ):
        study, residence = _code(row, "level_of_study"), _code(row, "tuition_type")
        price = _filled(
            {
                "level": _STUDY.get(study or 0),
                "tuition_and_fees": _price(row),
                "average_tuition_and_fees": _number(row.get("tuition_fees_ft")),
                "tuition": _number(row.get("tuition_ft")),
                "fees": _number(row.get("fees_ft")),
                "per_credit_hour": _number(row.get("credit_hour_charge_pt")),
            }
        )
        if len(price) < 2:
            continue
        same = next((one for one in lines if {**one, "for": None} == {**price, "for": None}), None)
        if same:
            cast("list[JsonValue]", same["for"]).append(_RESIDENCE.get(residence or 0, "any"))
        else:
            lines.append({**price, "for": [_RESIDENCE.get(residence or 0, "any")]})
    return [*lines]


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SchoolsAdapter(settings, http)]
