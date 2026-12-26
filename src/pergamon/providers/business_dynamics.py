"""Yearly business openings, closings and job growth from the U.S. Census Bureau.

Business Dynamics Statistics has one CSV table for each mix of place, industry, firm age and firm
size. Every table is sorted by year and then by its other key columns, and the largest pass 400 MB.
So a small table is read whole and a large one is searched by key, which reads only the parts that
hold the answer. Businesses with no employees are not counted, and no company is named.
"""

from __future__ import annotations

import asyncio
import csv
import difflib
import io
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    UpstreamError,
    UpstreamRejected,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.census_business import (
    _STATES,
    CensusBusinessAdapter,
    IndustrySearch,
    Place,
    _places_named,
)

PROVIDER = "census-business-dynamics"
HOSTS = ("www2.census.gov",)
_ROOT = "https://www2.census.gov/programs-surveys/bds"
_TABLES = f"{_ROOT}/tables/time-series/"
_LABELS = f"{_ROOT}/technical-documentation"
# Some of the publisher's cached copies ignore a request for a part and send the whole file. This
# ending gets a separate cached copy of the same file, and that one serves parts.
_IN_PARTS = "?part=0"
_FIRST_YEAR = 1978
_MOST_YEARS = 30
_HEAD = 65_536
_SMALL = 8_000_000  # A table up to this size is read whole and kept.
_PROBE = 4_096
_WINDOW = 262_144
_CACHE_SECONDS = 604_800

# The publisher's columns, in its order, with a plain name for each.
_FIELDS = {
    "firms": "firms",
    "estabs": "locations",
    "emp": "jobs",
    "denom": "average_jobs",
    "estabs_entry": "new_locations",
    "estabs_entry_rate": "new_locations_percent",
    "estabs_exit": "closed_locations",
    "estabs_exit_rate": "closed_locations_percent",
    "job_creation": "jobs_added",
    "job_creation_births": "jobs_added_at_new_locations",
    "job_creation_continuers": "jobs_added_at_open_locations",
    "job_creation_rate_births": "jobs_added_at_new_locations_percent",
    "job_creation_rate": "jobs_added_percent",
    "job_destruction": "jobs_lost",
    "job_destruction_deaths": "jobs_lost_at_closed_locations",
    "job_destruction_continuers": "jobs_lost_at_open_locations",
    "job_destruction_rate_deaths": "jobs_lost_at_closed_locations_percent",
    "job_destruction_rate": "jobs_lost_percent",
    "net_job_creation": "net_jobs",
    "net_job_creation_rate": "net_jobs_percent",
    "reallocation_rate": "job_turnover_percent",
    "firmdeath_firms": "closed_firms",
    "firmdeath_estabs": "closed_firm_locations",
    "firmdeath_emp": "closed_firm_jobs",
}
_REASONS = {
    "D": "withheld, too few firms",
    "S": "withheld, data quality",
    "X": "cannot be measured here",
    "N": "no rate, nothing to divide by",
}
_NEW = "a) 0"  # The age band of firms under one year old.
_OLDEST = "Left Censored"
_GEOGRAPHY = {"us": "", "state": "_st", "metro": "_msa", "county": "_st_cty"}
_AREA_KEYS = {"us": (), "state": ("st",), "metro": ("msa",), "county": ("st", "cty")}
_AREA_IDS = {"state": "state", "metro": "cbsa_code", "county": "county_fips"}
_INDUSTRY = {0: "", 2: "_sec", 3: "_vcn3", 4: "_vcn4"}
_INDUSTRY_KEYS = {0: (), 2: ("sector",), 3: ("vcnaics3",), 4: ("vcnaics4",)}
_SECTORS = {
    **dict.fromkeys(("31", "32", "33"), "31-33"),
    **dict.fromkeys(("44", "45"), "44-45"),
    **dict.fromkeys(("48", "49"), "48-49"),
}
_OUTSIDE = ("0", "111", "112", "92", "ZZ")
_NOT_COVERED = (
    "Farms, railroads, the Postal Service, private households and most government offices are not "
    "covered."
)

_FIPS = {fips: (code, name) for code, (fips, name) in _STATES.items()}
_STATE_NAMES = {
    re.sub("[^a-z]", "", key.casefold()): code
    for code, (_, name) in _STATES.items()
    for key in (code, name)
} | {"washingtondc": "DC"}
# Short names at each level. A region of several counties is only a metro, so it is never read as
# one of its counties.
_NICKNAMES = {
    "metro": {
        "bay area": "San Francisco, CA",
        "dfw": "Dallas-Fort Worth, TX",
        "la": "Los Angeles, CA",
        "new york city": "New York, NY",
        "nyc": "New York, NY",
        "philly": "Philadelphia, PA",
        "san francisco bay area": "San Francisco, CA",
        "sf": "San Francisco, CA",
        "silicon valley": "San Jose, CA",
        "south florida": "Miami, FL",
        "twin cities": "Minneapolis-St. Paul, MN",
        "vegas": "Las Vegas, NV",
    },
    "county": {
        "brooklyn": "Kings County, NY",
        "la": "Los Angeles County, CA",
        "manhattan": "New York County, NY",
        "philly": "Philadelphia County, PA",
        "sf": "San Francisco County, CA",
        "staten island": "Richmond County, NY",
    },
}
_COUNTY_WORDS = r"(?i)\b(?:city and borough|census area|planning region|county|parish|borough|"
_COUNTY_WORDS += r"municipality)\b"


_COMPANIES = r"(?i)\b(?:company|companies|firms?|business|businesses|industry)\b"


def _plain(text: str) -> str:
    """The words for a business, without plurals and words such as companies and services."""
    words = re.findall("[a-z]+", re.sub(_COMPANIES, " ", text.casefold()))
    return " ".join(word.rstrip("s") for word in words if word not in ("service", "services"))


# Everyday words for a whole group of industries. The search for exact industries would pick one
# small part of the group.
_GROUPS = {
    _plain(word): code
    for code, words in {
        "23": "contractors",
        "236": "builders, general contractors",
        "238": "skilled trades",
        "31-33": "industrial",
        "48-49": "logistics",
        "484": "trucking",
        "517": "communications, telecom, telecommunications",
        "52": "financial, financial services",
        "522": "lending",
        "523": "investment, investments",
        "524": "insurance",
        "531": "real estate",
        "562": "waste, waste management",
        "611": "schools",
        "62": "medical",
        "622": "hospitals",
        "71": "leisure, sports",
        "72": "hospitality",
        "721": "accommodation",
        "812": "personal services",
        "813": "nonprofits",
    }.items()
    for word in words.split(", ")
}
_STATE_NAMED = rf"(?i)\b(?:{'|'.join(name for _, name in _STATES.values())})\b"
_WHOLE_US = (
    r"(?i)\s+(?:in|across)\s+(?:the\s+)?(?:u\.?s\.?(?:a\.?)?|united states|america|country)$"
)

_NOTE = (
    "A location is one place of business with paid employees. A firm is a whole company, and it "
    "counts once in each area and industry where it has a location, so do not add firms across "
    "areas or industries. Businesses with no employees are not counted. The source does not name "
    "the firms. A new firm is under one year old. closed_firms counts only firms that closed every "
    "location. Location percents use the average of this and "
    "last year's locations, and job percents use average_jobs."
)
_NOTE_NO_NEW = "New firms are not published for one industry in a county."
_NOTE_MISSING = (
    "An empty field is listed in missing with the reason. A withheld number is not zero."
)

Row = dict[str, str]
Key = tuple[str, ...]
RankBy = Literal[
    "new_firms",
    "new_firm_share_percent",
    "new_locations",
    "new_locations_percent",
    "net_jobs",
    "net_jobs_percent",
    "jobs_added",
    "closed_locations",
    "closed_locations_percent",
    "closed_firms",
    "jobs_lost",
    "firms",
    "locations",
    "jobs",
]


def _state(value: object) -> object:
    if not isinstance(value, str):
        return value
    code = _STATE_NAMES.get(re.sub("[^a-z]", "", value.casefold()))
    if code is None:
        raise ValueError(
            "Use a US state or DC, such as TX or Texas. Puerto Rico has separate files that this "
            "source does not read"
        )
    return code


_INDUSTRY_HELP = (
    "Plain words such as construction or restaurants, or a NAICS code. Leave places out of it. "
    "Areas have only whole sectors, so restaurants there means all lodging and food service."
)
_YEAR_HELP = "Leave out for the newest. A year covers the 12 months to its March."


class _Area(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None, max_length=40, description="One US state, such as TX or Texas."
    )
    metro: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="One metro or smaller micro area, such as Austin, TX, or its CBSA code.",
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="One county, such as Travis County, TX, or its 5-digit FIPS code.",
    )
    industry: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description=f"{_INDUSTRY_HELP} Leave out for all industries.",
    )

    _check_state = field_validator("state", mode="before")(_state)

    @model_validator(mode="after")
    def _one_place(self) -> _Area:
        if self.metro and self.county:
            raise ValueError("Use metro or county and not both")
        return self


class GrowthRank(_Area):
    rank: Literal["states", "metros", "counties", "industries"] = Field(
        description="What to put in order."
    )
    rank_by: RankBy | None = Field(
        default=None,
        description=(
            "The number to sort by. The default is new_firms, or new_locations for one industry "
            "by county, where new firms are not published."
        ),
    )
    order: Literal["highest", "lowest"] = Field(
        default="highest", description="Which end comes first."
    )
    industry_digits: Literal[2, 3, 4] | None = Field(
        default=None,
        description=(
            "Only for rank industries. 2 is whole sectors and 4 is the most exact. Lengths 3 and "
            "4 are for the whole US only. The default is 2, or 4 inside one industry."
        ),
    )
    year: int | None = Field(default=None, ge=_FIRST_YEAR, le=2100, description=_YEAR_HELP)
    min_locations: int | None = Field(
        default=None,
        ge=0,
        le=1_000_000,
        description=(
            "Leave out areas or industries with fewer locations. The default is 100 when sorting "
            "by a percent, because small places swing the most, and 0 otherwise."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="How many rows to return.")
    offset: int = Field(
        default=0, ge=0, le=5_000, description="Rows to skip. Pass next_cursor from the last page."
    )

    @model_validator(mode="after")
    def _fits_the_rank(self) -> GrowthRank:
        areas = self.rank != "industries"
        if areas and (self.metro or self.county):
            raise ValueError("Use metro or county only with rank industries, or use growth.trend")
        if self.rank == "states" and self.state:
            raise ValueError("Leave out state to rank states. For one state use growth.trend")
        if areas and self.industry_digits:
            raise ValueError("Use industry_digits only with rank industries")
        if (self.state or self.metro or self.county) and (self.industry_digits or 2) > 2:
            raise ValueError("Areas have only whole sectors, so use industry_digits 2 or no area")
        if (self.state or self.metro or self.county) and self.industry and not areas:
            raise ValueError("Areas have only whole sectors, so leave out industry or the area")
        return self


class GrowthTrend(_Area):
    from_year: int | None = Field(
        default=None,
        ge=_FIRST_YEAR,
        le=2100,
        description="First year. The default gives 10 years. One call covers up to 30.",
    )
    to_year: int | None = Field(
        default=None, ge=_FIRST_YEAR, le=2100, description=f"Last year. {_YEAR_HELP}"
    )

    @model_validator(mode="after")
    def _in_order(self) -> GrowthTrend:
        if self.from_year and self.to_year and self.from_year > self.to_year:
            raise ValueError("from_year must not be after to_year")
        return self


class FirmProfile(_Area):
    year: int | None = Field(default=None, ge=_FIRST_YEAR, le=2100, description=_YEAR_HELP)


@dataclass(frozen=True, slots=True)
class Table:
    url: str
    columns: tuple[str, ...]
    start: int
    total: int
    version: str
    modified: datetime | None
    content: bytes | None

    @property
    def file_date(self) -> str | None:
        return self.modified.date().isoformat() if self.modified else None


@dataclass(frozen=True, slots=True)
class Part:
    content: bytes
    total: int
    version: str


@dataclass(frozen=True, slots=True)
class Area:
    """One place with its key in the tables."""

    level: str
    code: str
    name: str
    key: Key


@dataclass(frozen=True, slots=True)
class Industry:
    code: str
    name: str
    digits: int
    note: str = ""


_US = Area("us", "US", "United States", ())
_ALL = Industry("", "All industries", 0, _NOT_COVERED)


def _key(line: bytes, width: int) -> Key:
    return tuple(line.decode("utf-8", "replace").split(",", width)[:width])


def _value(cell: str) -> int | float | None:
    if re.fullmatch(r"-?\d+", cell):
        return int(cell)
    return float(cell) if re.fullmatch(r"-?\d+\.\d+", cell) else None


def _percent(part: JsonValue, whole: JsonValue) -> float | None:
    if isinstance(part, int | float) and isinstance(whole, int | float) and whole:
        return round(100 * part / whole, 2)
    return None


def _why(cell: str) -> str:
    return _REASONS.get(cell, "not published")


def _share(part: str, whole: str) -> tuple[float | None, str]:
    """One published number as a percent of another, and the reason when it is empty."""
    empty = next((cell for cell in (part, whole) if _value(cell) is None), "N")
    return _percent(_value(part), _value(whole)), _why(empty)


def _numbers(row: Row) -> dict[str, JsonValue]:
    """Every published number of one row under a plain name, and a reason for each empty one."""
    facts: dict[str, JsonValue] = {name: _value(row[col]) for col, name in _FIELDS.items()}
    facts["missing"] = {
        name: _why(row[col]) for col, name in _FIELDS.items() if facts[name] is None
    }
    return facts


def _growth(row: Row, new: Row | None, tables: list[Table]) -> dict[str, JsonValue]:
    """The numbers of one row, led by its new firms, which come from the table of firm ages."""
    facts = _numbers(row) | {"source_url": tables[0].url}
    if new is None:
        return facts
    missing = cast("dict[str, JsonValue]", facts["missing"])
    first: dict[str, JsonValue] = {"new_firms": _value(new["firms"])}
    first["new_firm_share_percent"], no_share = _share(new["firms"], row["firms"])
    first["new_firm_jobs"] = _value(new["emp"])
    gone = {
        "new_firms": _why(new["firms"]),
        "new_firm_share_percent": no_share,
        "new_firm_jobs": _why(new["emp"]),
    }
    missing.update({name: why for name, why in gone.items() if first[name] is None})
    return first | facts | {"new_firms_source_url": tables[-1].url}


def _band(row: Row, column: str) -> str:
    """An age or size such as ``g) 6 to 10`` in plain words."""
    text = row[column].partition(") ")[2]
    if column.startswith("fsize"):
        text = re.sub(r"\d{4,}", lambda found: f"{int(found[0]):,}", text)
        return f"{text.replace('+', ' or more')} employees"
    if text == _OLDEST:
        return f"started before {_FIRST_YEAR - 1}, exact age unknown"
    if text == "0":
        return "under 1 year"
    return "1 year" if text == "1" else f"{text.replace('+', ' or more')} years"


def _change(first: JsonValue, last: JsonValue) -> tuple[JsonValue, JsonValue]:
    if isinstance(first, int) and isinstance(last, int):
        return last - first, _percent(last - first, first)
    return None, None


def _county_name(code: str, label: str) -> str:
    """The labels say Harris, TX for Harris County, TX. Codes from 500 on are cities."""
    name, _, state = label.rpartition(", ")
    if state in ("AK", "DC"):
        return label
    if state == "CT":
        return f"{name} Planning Region, CT"
    if code[2:] >= "500":
        return label if name.endswith("City") else f"{name} city, {state}"
    return f"{name} {'Parish' if state == 'LA' else 'County'}, {state}"


def _read_labels(content: bytes) -> list[Row]:
    return list(csv.DictReader(io.StringIO(content.decode("utf-8-sig", "replace"))))


def _split_state(text: str) -> tuple[str, str]:
    """A typed place without its state, and the state as two letters or nothing."""
    # West Virginia has to be tried before Virginia.
    for code, (_, name) in sorted(_STATES.items(), key=lambda state: -len(state[1][1])):
        if found := re.fullmatch(rf"(?i)(.+?)[\s,]+(?:{name}|{code})", text):
            return found[1], code
    return text, ""


def _short_name(text: str) -> tuple[str, str]:
    """The key of a typed place in ``_NICKNAMES``, or nothing, and the state typed after it."""
    # South Florida is a region and not a place called South in Florida.
    for place, state in ((text, ""), _split_state(_place_text(text))):
        bare = re.sub(r"(?i)\b(?:the|county|borough|metro(?:politan)?(?: area)?)\b", " ", place)
        name = " ".join(re.findall("[a-z]+", bare.casefold()))
        if any(name in names for names in _NICKNAMES.values()):
            return name, state
    return "", ""


def _place_text(text: str) -> str:
    """A typed place with short forms written out and the state as two letters."""
    text = re.sub(r"(?i)\bgreater\b|\bmsa\b", " ", text)
    text = re.sub(r"\b([A-Za-z])\.\s?([A-Za-z])\.?(?!\w)", r"\1\2", text)  # D.C. is DC.
    text = re.sub(r"(?i)\bft\b\.?", "Fort", text).strip()
    place, state = _split_state(text)
    return f"{place}, {state}" if state else text


def _spellings(text: str, level: str) -> list[str]:
    """Ways to write one typed place, such as De Kalb GA, DeKalb and De Kalb County, GA."""
    name, state = _short_name(text)
    nickname = _NICKNAMES[level].get(name, "")
    plain = nickname if nickname and nickname.endswith(state) else _place_text(text)
    found = [plain]
    if level == "county":
        bare = re.sub(_COUNTY_WORDS, " ", plain).strip(" ,")
        place, state = _split_state(bare)
        kind = "Parish" if state == "LA" else "County"
        found += [bare, f"{place.strip()} {kind}{f', {state}' if state else ''}"]
    # Billings, MT is in Montana. Mt. Vernon, WA is Mount Vernon.
    return found + [re.sub(r"(?i)\bmt\b\.?", "Mount", spelling) for spelling in found]


def _close_names(text: str, places: Mapping[str, Place]) -> list[str]:
    """Names with a city or county spelled almost like the typed one."""

    def bare(name: str) -> str:
        return re.sub(rf"{_COUNTY_WORDS}|\bcity\b", "", name).strip(" ,").casefold()

    held: dict[str, list[str]] = {}
    for place in places.values():
        for part in place.name.rpartition(",")[0].split("-"):
            held.setdefault(bare(part), []).append(place.name)
    typed = re.sub(r"\bmt\b\.?", "mount", bare(_split_state(_place_text(text))[0]))
    return [name for part in difflib.get_close_matches(typed, held, 3, 0.8) for name in held[part]]


def _find_place(text: str, level: str, state: str | None, places: Mapping[str, Place]) -> str:
    if text in places and (state is None or _in_state(state, text, places)):
        return text
    word = "metro area" if level == "metro" else "county"
    other = "county" if level == "metro" else "metro"
    name, typed_state = _short_name(text)
    nickname = _NICKNAMES[other].get(name, "")
    own_state = nickname[-2:]
    if (
        nickname
        and name not in _NICKNAMES[level]
        and (state or typed_state or own_state) == own_state
    ):
        raise InvalidOptions(
            f"{text} is one county and not a metro area. Use county, or add the state of a metro "
            "area with that name"
            if level == "metro"
            else f"{text} is a region and not one county. Use metro, or name one of its counties"
        )
    found: list[str] = []
    for spelling in [] if text.isdigit() else _spellings(text, level):
        found = found or [
            code
            for code in _places_named(spelling, level, places)
            if state is None or _in_state(state, code, places)
        ]
    if len(found) == 1:
        return found[0]
    if found:
        choices = ", ".join(f"{places[code].name} ({code})" for code in found[:12])
        more = f" and {len(found) - 12:,} more" if len(found) > 12 else ""
        raise InvalidOptions(
            f"{text} fits more than one {word}: {choices}{more}. Use one code or add the state"
        )
    where = f" in {_STATES[state][1]}" if state else ""
    hint = f"Use a name with its state, such as {'Austin' if level == 'metro' else 'Travis'}, TX"
    if level == "county" and re.search(r"(?i)^09|\bct\b|connecticut", f"{text} {state}"):
        hint = "Connecticut has planning regions here and not counties, such as Capitol, CT"
    elif text in places:
        hint = f"{text} is {places[text].name}"
    elif close := [] if text.isdigit() else _close_names(text, places):
        hint = f"Names spelled almost the same: {'. '.join(close[:6])}"
    raise InvalidOptions(f"{text} is not a {word}{where} in these tables. {hint}")


def _sector_named(names: Mapping[str, str], text: str) -> str | None:
    """The one sector whose name starts with the typed words, such as professional services."""

    def words(value: str) -> list[str]:
        return [w for w in re.findall("[a-z]+", value.casefold()) if w not in ("and", "the", "of")]

    typed = words(text)
    held = {code: words(name) for code, name in names.items() if len(code) == 2 or "-" in code}
    found = [
        code
        for code, name in held.items()
        if typed and typed[0] == name[0] and set(typed) <= set(name)
    ]
    return found[0] if len(found) == 1 else None


def _shorten(names: Mapping[str, str], code: str, digits: int) -> str | None:
    """The average covered code of at most this many digits that holds the given one."""
    for length in range(min(digits, len(code)), 2, -1):
        if code[:length] in names:
            return code[:length]
    sector = _SECTORS.get(code[:2], code[:2])
    return sector if sector in names and not code.startswith(_OUTSIDE) else None


def _inside(code: str, whole: str) -> bool:
    return _SECTORS.get(code[:2], code[:2]) == whole if "-" in whole else code.startswith(whole)


class BusinessDynamicsAdapter(SourceAdapter):
    provider_id = PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory()
        self._industries = CensusBusinessAdapter(settings, http)
        self._most = settings.max_response_bytes // 2
        self._by_parts: set[str] = set()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"growth.rank", "growth.trend", "firms.profile"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Census Business Dynamics",
            description=(
                "Plan territories and size markets: which states, metro areas, counties and "
                "industries add new companies and jobs, and how many close, each year since 1978."
            ),
            homepage="https://www.census.gov/programs-surveys/bds.html",
            license="U.S. Government work, public domain in the United States",
            attribution="U.S. Census Bureau, Business Dynamics Statistics",
            capabilities=(
                CapabilityDescriptor(
                    id="growth.rank",
                    summary=(
                        "Find which states, metro areas, counties or industries are growing "
                        "fastest or adding the most new companies, new locations or jobs."
                    ),
                    input_model=GrowthRank,
                ),
                CapabilityDescriptor(
                    id="growth.trend",
                    summary=(
                        "See how many companies start, how many locations open and close and how "
                        "many jobs are added each year in one state, metro area, county or "
                        "industry."
                    ),
                    input_model=GrowthTrend,
                ),
                CapabilityDescriptor(
                    id="firms.profile",
                    summary=(
                        "See what share of new companies survive one to five years, and how old "
                        "and how large the companies in a state, metro area, county or industry "
                        "are."
                    ),
                    input_model=FirmProfile,
                ),
            ),
        )

    # Reading the tables

    async def _part(self, url: str, start: int, size: int) -> tuple[Part, datetime | None]:
        size = min(size, self._most)
        endings = [_IN_PARTS] if url in self._by_parts else ["", _IN_PARTS]
        for ending in endings:
            try:
                reply = await self._http.get(
                    url + ending,
                    allowed_hosts=HOSTS,
                    # A compressed reply would make byte offsets meaningless.
                    headers={
                        "Range": f"bytes={start}-{start + size - 1}",
                        "Accept-Encoding": "identity",
                    },
                    timeout_seconds=120.0,
                )
                break
            except UpstreamResponseTooLarge:
                self._by_parts.add(url)
        else:
            raise UpstreamError(f"{PROVIDER} did not send {url} in parts. Try again in a minute")
        ensure_success(reply, provider=PROVIDER)
        if reply.status_code == 206:
            found = re.fullmatch(r"bytes (\d+)-\d+/(\d+)", reply.header("content-range") or "")
            if found is None or int(found[1]) != start:
                raise UpstreamError(f"{PROVIDER} returned a different part of {url}")
            content, total = reply.content, int(found[2])
        else:
            content, total = reply.content[start : start + size], len(reply.content)
        if len(content) != min(size, total - start):
            raise UpstreamError(f"{PROVIDER} sent a part of {url} cut short")
        date = reply.header("last-modified") or ""
        try:
            modified = parsedate_to_datetime(date)
        except (TypeError, ValueError):
            modified = None
        return Part(content, total, f"{date} {total}"), modified

    def _same(self, part: Part, version: str, url: str) -> None:
        if part.version != version:
            self._memory = Memory()
            raise UpstreamError(f"{PROVIDER} replaced {url} during the read. Try again")

    async def _open(self, url: str) -> Table:
        async def build() -> Table:
            head, modified = await self._part(url, 0, _HEAD)
            first = head.content.partition(b"\n")[0]
            columns = tuple(first.decode("utf-8-sig", "replace").strip().split(","))
            for name in ("year", *_FIELDS):
                if name not in columns:
                    raise UpstreamError(f"{PROVIDER} file {url} no longer has the column {name}")
            held = len(head.content)
            content = head.content if held == head.total else None
            if held < head.total <= min(_SMALL, self._most):
                rest, _ = await self._part(url, held, head.total - held)
                self._same(rest, head.version, url)
                content = head.content + rest.content
            return Table(url, columns, len(first) + 1, head.total, head.version, modified, content)

        return await self._memory.remember(url, build)

    async def _read(self, table: Table, start: int, size: int) -> bytes:
        size = min(size, table.total - start)
        if table.content is not None:
            return table.content[start : start + size]
        part, _ = await self._part(table.url, start, size)
        self._same(part, table.version, table.url)
        return part.content

    async def _rows(
        self, table: Table, key: Key, keep: Mapping[str, str], near: int | None = None
    ) -> tuple[list[Row], int]:
        """The rows whose first columns equal ``key``, and the byte where they start.

        ``near`` is a guess at that byte. A good guess saves the search.
        """
        width = len(key)
        low, high = table.start, table.total
        at, size, held = (low + high) // 2, _PROBE, b""
        if near is not None:
            at, size = max(low, min(near, high) - _WINDOW // 2), _WINDOW
        while high - low > _WINDOW:
            text = await self._read(table, at, size)
            first = 0 if at == table.start else text.find(b"\n") + 1
            block = text[first : text.rfind(b"\n") + 1]
            if not block:
                raise UpstreamError(f"{PROVIDER} changed the layout of {table.url}")
            if _key(block, width) >= key:
                high = at + first
            elif _key(block[block.rfind(b"\n", 0, -1) + 1 :], width) < key:
                low = at + first + len(block)
            else:
                low, held = at + first, block
                break
            at, size = (low + high) // 2, _PROBE
        found: list[Row] = []
        spots = [(table.columns.index(name), value) for name, value in keep.items()]
        begin, at, size = low, low + len(held), _WINDOW
        while True:
            *lines, held = held.split(b"\n")
            for line in lines:
                here = _key(line, width)
                if here > key:
                    return found, begin
                if here < key:
                    if found:
                        raise UpstreamError(f"{PROVIDER} no longer sorts {table.url} by its keys")
                    begin += len(line) + 1
                else:
                    cells = line.decode("utf-8", "replace").rstrip("\r").split(",")
                    if len(cells) != len(table.columns):
                        raise UpstreamError(f"{PROVIDER} sent a row with the wrong number of cells")
                    if all(cells[index] == value for index, value in spots):
                        found.append(dict(zip(table.columns, cells, strict=True)))
            if at >= table.total:
                return found, begin
            more = await self._read(table, at, size)
            at += len(more)
            held += more if at < table.total or more.endswith(b"\n") else more + b"\n"
            size = min(size * 2, self._most)

    async def _release(self) -> int:
        """The newest year with tables. A new folder can appear before its files do."""

        async def build() -> int:
            reply = await self._http.get(_TABLES, allowed_hosts=HOSTS)
            ensure_success(reply, provider=PROVIDER)
            years = {int(year) for year in re.findall(r'href="(\d{4})/"', reply.text)}
            for year in sorted(years, reverse=True):
                try:
                    await self._open(self._url(year, _US, _ALL))
                except UpstreamRejected as exc:
                    if exc.upstream_status != 404:
                        raise
                    continue
                return year
            raise UpstreamError(f"{PROVIDER} no longer lists its yearly tables at {_TABLES}")

        return await self._memory.remember(_TABLES, build)

    @staticmethod
    def _url(release: int, area: Area, industry: Industry, split: str = "") -> str:
        name = f"{_GEOGRAPHY[area.level]}{_INDUSTRY[industry.digits]}{split}"
        return f"{_TABLES}{release}/bds{release}{name}.csv"

    async def _series(
        self, table: Table, years: Iterable[int], key: Key, keep: Mapping[str, str]
    ) -> dict[int, list[Row]]:
        """The rows of each year. A year is about as long as the next one, so the spot is known."""
        average = table.total // (await self._release() - _FIRST_YEAR + 1)
        found: dict[int, list[Row]] = {}
        spots: list[int] = []
        for year in sorted(years, reverse=True):
            near = 2 * spots[-1] - spots[-2] if len(spots) > 1 else None
            if len(spots) == 1:
                near = spots[0] - average
            found[year], spot = await self._rows(table, (str(year), *key), keep, near)
            spots.append(spot)
        return found

    async def _labels(self, name: str, *columns: str) -> list[Row]:
        url = f"{_LABELS}/{name}"

        async def build() -> list[Row]:
            reply = await self._http.get(url, allowed_hosts=HOSTS)
            ensure_success(reply, provider=PROVIDER)
            rows = _read_labels(reply.content)
            if not rows or any(row.get(column) is None for row in rows for column in columns):
                raise UpstreamError(f"{PROVIDER} changed the layout of {url}")
            return rows

        return await self._memory.remember(url, build)

    async def _places(self, level: str) -> dict[str, Place]:
        if level == "metro":
            return {
                row["cbsa"]: Place(
                    row["name"], frozenset(_fips(row["name"].rpartition(", ")[2].split("-")))
                )
                for row in await self._labels("label_cbsa.csv", "cbsa", "name")
                if row["cbsa"] != "00000"
            }
        return {
            row["geoid"]: Place(_county_name(row["geoid"], row["name"]), frozenset({row["state"]}))
            for row in await self._labels(
                "label_county.csv", "geoid", "state", "county", "name"
            )
            if row["county"] != "000"
        }

    async def _names(self) -> dict[str, str]:
        rows = await self._labels("label_naics.csv", "naics", "name")
        return {r["naics"]: r["name"] for r in rows if not r["naics"].startswith(_OUTSIDE)}

    async def _area(self, options: _Area) -> Area:
        fips = _STATES[options.state][0] if options.state else None
        for level, text in (("metro", options.metro), ("county", options.county)):
            if text:
                places = await self._places(level)
                code = _find_place(text, level, options.state, places)
                return _area(level, code, places)
        return _area("state", fips, {}) if fips else _US

    async def _industry(self, text: str | None, digits: int) -> Industry:
        """The industry the words or code mean, at most ``digits`` long."""
        if text is None or re.fullmatch(r"(?i)(all|any|every|total)( industr\w+| sectors?)?", text):
            return _ALL
        names = await self._names()
        typed = re.sub(r"(?i)\bnaics\b|\bsector\b|\bcode\b", " ", text).strip(" :#")
        typed = re.sub(_WHOLE_US, "", typed)
        if place := await self._place_in(typed):
            raise InvalidOptions(
                f'Take "{place}" out of industry. A place goes in state, metro or county'
            )
        if len(typed) < 2:
            raise InvalidOptions(f"No industry here fits {text}. Try construction or 7225")
        unused = ""
        others: list[str] = []
        exact = re.fullmatch(r"\d{2,6}|\d\d-\d\d", typed) is not None
        if exact:
            code = typed
        elif known := _GROUPS.get(_plain(typed)) or _sector_named(
            names, re.sub(_COMPANIES, " ", typed)
        ):
            code = known
        else:
            hits, note = await self._search(typed)
            if not hits:
                why = note.partition("Newer codes can differ. ")[2]
                raise InvalidOptions(f"No industry here fits {text}. {why}".strip())
            code, others = hits[0], hits[1:] if len(hits[0].partition("-")[0]) > 2 else []
            left = re.search(r"These words are not part of the match: [^.]*\.", note)
            unused = left[0] if left else ""
            for word in re.findall(r"\w+", typed.casefold()):  # The search cuts Dallas to dalla.
                unused = re.sub(rf"(?<=[:,] ){word.rstrip('s')}(?=[,.])", word, unused)
        short = _shorten(names, code, digits)
        if short is None:
            raise InvalidOptions(
                f"No industry here fits {text}. {_NOT_COVERED} Try plain words such as "
                "construction, or a code such as 7225"
            )
        finest = code if exact else code[:4]  # Words fit a group of 4 digits as well as one of 6.
        wider = "-" not in code and len(finest) > len(short.partition("-")[0])
        why = "Only whole sectors are published here, so " if wider and digits == 2 else ""
        extra = f"{why}{text} is read as {'all of ' if wider else ''}{names[short]} ({short})."
        if not wider and (exact or typed.casefold() == names[short].casefold()):
            extra = ""
        also = {s: names[s] for c in others if (s := _shorten(names, c, digits)) and s != short}
        if also:
            fits = ", ".join(f"{name} ({c})" for c, name in list(also.items())[:3])
            extra += f" The words also fit {fits}."
        gap = _NOT_COVERED if short == "11" else ""
        size = 2 if "-" in short else len(short)
        return Industry(short, names[short], size, " ".join(filter(None, (extra, unused, gap))))

    async def _search(self, words: str) -> tuple[list[str], str]:
        """The codes that fit the words, best first, and the note that comes with them."""
        result = await self._industries.execute(
            "industries.search", IndustrySearch(query=words, limit=5), request_id=""
        )
        data = cast("dict[str, JsonValue]", result.data)
        return [str(row["naics"]) for row in cast("list[Row]", data["industries"])], str(
            data["note"]
        )

    async def _place_in(self, typed: str) -> str | None:
        """The place in words such as dentists in Georgia, which the industry search would drop."""
        if found := re.fullmatch(
            r"(?i).+?\s(?:in|near|around|within|across)\s+(?:the\s+)?(\S.+)", typed
        ):
            place = found[1]
            if place.upper() in _STATES or not (await self._search(place))[0]:
                return place
            cities = {
                city.casefold()
                for metro in (await self._places("metro")).values()
                for city in metro.name.rpartition(",")[0].split("-")
            }
            if place.casefold() in cities:
                return place
        if found := re.search(_STATE_NAMED, typed) or re.search(r",\s*([A-Za-z]{2})$", typed):
            place = found[0].strip(" ,")
            return place if len(place) > 2 or place.upper() in _STATES else None
        return None

    async def _year(self, asked: int | None) -> tuple[int, int]:
        release = await self._release()
        if asked and asked > release:
            raise InvalidOptions(
                f"{asked} is not published yet. The newest year is {release}. Leave out the year"
            )
        return asked or release, release

    # Answers

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "growth.rank" and isinstance(options, GrowthRank):
            return await self._rank(options)
        if capability_id == "growth.trend" and isinstance(options, GrowthTrend):
            return await self._trend(options)
        if capability_id == "firms.profile" and isinstance(options, FirmProfile):
            return await self._profile(options)
        raise InvalidOptions(f"Unknown capability {capability_id}")

    async def _rank(self, options: GrowthRank) -> AdapterResult:
        year, release = await self._year(options.year)
        by_industry = options.rank == "industries"
        places: dict[str, Place] = {}
        names: dict[str, str] = {}
        keep: dict[str, str] = {}
        if by_industry:
            digits = options.industry_digits or (4 if options.industry else 2)
            within, area = await asyncio.gather(
                self._industry(options.industry, max(digits - 1, 2)), self._area(options)
            )
            names, kind = await self._names(), Industry("", "", digits)
            keys, key = _INDUSTRY_KEYS[digits], (str(year), *area.key)
        else:
            level = {"states": "state", "metros": "metro", "counties": "county"}[options.rank]
            within = await self._industry(options.industry, 2)
            places = {} if level == "state" else await self._places(level)
            area, kind, keys, key = Area(level, "", "", ()), within, _AREA_KEYS[level], (str(year),)
            if within.code:
                keep = {"sector": within.code}
            if options.state and level == "county":
                key = (*key, _STATES[options.state][0])
        no_new = area.level == "county" and bool(kind.digits)
        rank_by = options.rank_by or ("new_locations" if no_new else "new_firms")
        if no_new and rank_by in ("new_firms", "new_firm_share_percent"):
            raise InvalidOptions(
                "Census does not publish new firms for one industry in one county. Sort by "
                "new_locations, leave out industry, or rank metros or states"
            )
        tables, rows, new = await self._with_new(release, area, kind, key, keep, keys)

        found: list[dict[str, JsonValue]] = []
        small = 0
        least = options.min_locations
        if least is None:
            least = 100 if rank_by.endswith("_percent") else 0
        for row in rows:
            code = "".join(row[name] for name in keys)
            if by_industry:
                if not _inside(code, within.code):
                    continue
                about = _about(area, Industry(code, names.get(code, code), kind.digits), year)
            else:
                if options.rank == "counties" and row["cty"] == "999":
                    continue
                if options.state and not _in_state(options.state, code, places):
                    continue
                about = _about(_area(area.level, code, places), within, year)
            facts = about | _growth(row, new.get(code), tables)
            if least and cast(int, facts["locations"] or 0) < least:
                small += 1
                continue
            found.append(facts)

        sign = -1 if options.order == "highest" else 1

        def place(facts: dict[str, JsonValue]) -> tuple[bool, float, float]:
            value = facts[rank_by]
            size = cast(int, facts["locations"] or 0)
            return value is None, sign * cast(float, value or 0), -size

        found.sort(key=place)
        hidden = sum(facts[rank_by] is None for facts in found)
        ranked = len(found) - hidden
        page: list[dict[str, JsonValue]] = [
            {"rank": number if number <= ranked else None, **facts}
            for number, facts in enumerate(found, 1)
        ][options.offset : options.offset + options.limit]
        notes = [within.note, _NOTE, _NOTE_MISSING, _NOTE_NO_NEW if no_new else ""]
        if not page:
            why = (
                f"The list has {len(found):,} rows, so offset {options.offset:,} is past its end."
                if found
                else f"Nothing has {least:,} or more locations here. Lower min_locations."
                if small
                else "No row fits. Census has no such table row for this industry or state."
            )
            notes.insert(0, why)
        if hidden:
            notes.append(
                f"Rows at the end with no rank, because Census gives no {rank_by}: {hidden:,}."
            )
        if small:
            notes.append(f"Rows left out with under {least:,} published locations: {small:,}.")
        if options.rank == "counties":
            notes.append("Locations that Census ties to a state but to no county are left out.")
        if options.rank == "metros":
            notes.append("Metros include smaller micro areas.")
            if options.state:
                notes.append("A metro that crosses into the state is counted whole.")
        items = [_observation(facts, rank_by, f"rank:{options.rank}") for facts in page]
        end = options.offset + len(page)
        return _result(
            {options.rank: page, "count": len(page), "total": len(found), "ranked_by": rank_by},
            items,
            notes,
            (year, release),
            tables,
            Page(total=len(found), next_cursor=str(end) if page and end < len(found) else None),
        )

    async def _with_new(
        self,
        release: int,
        area: Area,
        industry: Industry,
        key: Key,
        keep: Mapping[str, str],
        keys: Key,
    ) -> tuple[list[Table], list[Row], dict[str, Row]]:
        """The rows under one key, and the new firms of each by its ``keys`` columns."""
        table = await self._open(self._url(release, area, industry))
        if area.level == "county" and industry.digits:
            return [table], (await self._rows(table, key, keep))[0], {}
        ages = await self._open(self._url(release, area, industry, "_fac"))
        (rows, _), (new, _) = await asyncio.gather(
            self._rows(table, key, keep), self._rows(ages, key, {**keep, "fagecoarse": _NEW})
        )
        return [table, ages], rows, {"".join(row[name] for name in keys): row for row in new}

    async def _trend(self, options: GrowthTrend) -> AdapterResult:
        last, release = await self._year(options.to_year)
        first = options.from_year or max(last - 9, _FIRST_YEAR)
        if first > last:
            raise InvalidOptions(f"The newest year is {release}. Use an earlier from_year")
        if last - first >= _MOST_YEARS:
            raise InvalidOptions(
                f"One call covers at most {_MOST_YEARS} years. Set from_year and to_year closer"
            )
        area = await self._area(options)
        industry = await self._industry(options.industry, 4 if area is _US else 2)
        key = (*area.key, *([industry.code] if industry.code else []))
        years = range(first, last + 1)
        table = await self._open(self._url(release, area, industry))
        tables = [table]
        new: dict[int, list[Row]] = {}
        if area.level == "county" and industry.code:
            found = await self._series(table, years, key, {})
        else:
            ages = await self._open(self._url(release, area, industry, "_fac"))
            tables.append(ages)
            found, new = await asyncio.gather(
                self._series(table, years, key, {}), self._series(ages, years, (*key, _NEW), {})
            )
        rows: list[dict[str, JsonValue]] = [
            _about(area, industry, year) | _growth(row, next(iter(new.get(year, [])), None), tables)
            for year in years
            for row in found[year]
        ]
        notes = [industry.note, _NOTE, _NOTE_MISSING, "" if new else _NOTE_NO_NEW]
        change: dict[str, JsonValue] = {}
        if rows:
            change = {"from_year": rows[0]["year"], "to_year": rows[-1]["year"]}
            for name in ("firms", "locations", "jobs", "new_firms", "new_locations"):
                if name not in rows[0]:
                    continue
                number, percent = _change(rows[0][name], rows[-1][name])
                change |= {f"{name}_change": number, f"{name}_change_percent": percent}
            notes.append("change compares the last row with the first row.")
            if None in change.values():
                notes.append("An empty change means that one of the two numbers is withheld.")
        else:
            notes.insert(0, "Census has no row for this place and industry in these years.")
        gone = [str(year) for year in years if not found[year]]
        if rows and gone:
            notes.append(f"Census has no row for {', '.join(gone)}.")
        items = [_observation(facts, "net_jobs", "trend") for facts in rows]
        return _result(
            {"years": rows, "count": len(rows), "change": change},
            items,
            notes,
            (last, release),
            tables,
            Page(total=len(rows), next_cursor=None),
        )

    async def _profile(self, options: FirmProfile) -> AdapterResult:
        year, release = await self._year(options.year)
        area = await self._area(options)
        industry = await self._industry(options.industry, 4 if area is _US else 2)
        if area.level == "county" and industry.code:
            raise InvalidOptions(
                "Census publishes firm ages and sizes of a county only for all industries "
                "together. Leave out industry, or use the metro or the state"
            )
        key = (*area.key, *([industry.code] if industry.code else []))
        wide = area.level in ("metro", "county")
        age, size = ("fagecoarse", "fsizecoarse") if wide else ("fage", "fsize")
        by_age, by_size = await asyncio.gather(
            self._open(self._url(release, area, industry, "_fac" if wide else "_fa")),
            self._open(self._url(release, area, industry, "_fzc" if wide else "_fz")),
        )
        starts = [] if wide else [y for y in range(year - 5, year) if y >= _FIRST_YEAR]
        (ages, _), (sizes, _), started = await asyncio.gather(
            self._rows(by_age, (str(year), *key), {}),
            self._rows(by_size, (str(year), *key), {}),
            self._series(by_age, starts, (*key, _NEW), {}),
        )
        survival = [
            _survival(started[year - years][0], row, years, year)
            for years, row in enumerate(ages[1:6], 1)
            if started.get(year - years)
        ]
        about = _about(area, industry, year)
        # A band that cannot exist yet holds no firms. A withheld one does, so the published total
        # is needed.
        tables, total = [by_age, by_size], ""
        if any(row["firms"] in ("D", "S") for row in (*ages, *sizes)):
            tables.append(await self._open(self._url(release, area, industry)))
            total = (await self._rows(tables[-1], (str(year), *key), {}))[0][0]["firms"]
        groups: dict[str, list[dict[str, JsonValue]]] = {}
        items: list[Primitive] = []
        for name, column, rows, table in (
            ("ages", age, ages, by_age),
            ("sizes", size, sizes, by_size),
        ):
            cells = [row["firms"] for row in rows]
            whole = str(sum(int(_value(cell) or 0) for cell in cells))
            if not {"D", "S"}.isdisjoint(cells):
                whole = total
            groups[name] = []
            for row in rows:
                share, why = _share(row["firms"], whole)
                facts: dict[str, JsonValue] = {
                    "firm_age" if name == "ages" else "firm_employees": _band(row, column),
                    "share_of_firms_percent": share,
                    **_numbers(row),
                }
                if share is None:
                    cast("dict[str, JsonValue]", facts["missing"])["share_of_firms_percent"] = why
                groups[name].append(facts)
                items.append(
                    _observation(
                        about | facts | {"source_url": table.url},
                        "firms",
                        f"{name}:{row[column].partition(')')[0]}",
                    )
                )
        notes = [
            industry.note,
            _NOTE,
            _NOTE_MISSING,
            "A firm's age is the age of its oldest location, and its size is all its US employees. "
            "Percents of 200 only mean that every location in the row is new.",
        ]
        if _value(total) is not None:
            notes.append(
                "Where a firm count is withheld, share_of_firms_percent uses the published total "
                "of firms, so the shares shown do not add up to 100."
            )
        if not ages and not sizes:
            notes.insert(0, "Census has no row for this place and industry in this year.")
        elif wide:
            notes.append(
                "survival is empty because Census groups firm ages 1 to 5 together for metros and "
                "counties. Use the state."
            )
        elif survival:
            notes.append(
                "survival compares firms of one age with the new firms of their starting year. A "
                "firm that was sold, or moved into or out of the area or industry, changes it, so "
                "read it as close and not exact."
            )
        else:
            notes.append("survival is empty because no earlier year is published.")
        data: dict[str, object] = {"place_and_industry": about, "survival": survival, **groups}
        return _result(
            data,
            items,
            notes,
            (year, release),
            tables,
            Page(total=len(items), next_cursor=None),
        )


def _fips(codes: Iterable[str]) -> list[str]:
    return [_STATES[code][0] for code in codes if code in _STATES]


def _in_state(state: str, code: str, places: Mapping[str, Place]) -> bool:
    return code in places and _STATES[state][0] in places[code].states


def _area(level: str, code: str, places: Mapping[str, Place]) -> Area:
    if level == "state":
        return Area(level, *_FIPS.get(code, (code, code)), (code,))
    name = places[code].name if code in places else code
    return Area(level, code, name, (code[:2], code[2:]) if level == "county" else (code,))


def _about(area: Area, industry: Industry, year: int) -> dict[str, JsonValue]:
    return {
        "area_type": area.level,
        "area_code": area.code,
        "area_name": area.name,
        "naics": industry.code or None,
        "industry": industry.name,
        "year": year,
    }


def _survival(started: Row, now: Row, years: int, year: int) -> dict[str, JsonValue]:
    share, why = _share(now["firms"], started["firms"])
    facts: dict[str, JsonValue] = {
        "years_after_start": years,
        "started_in": year - years,
        "firms_started": _value(started["firms"]),
        "firms_still_open": _value(now["firms"]),
        "still_open_percent": share,
    }
    if share is None:
        facts["missing_reason"] = why
    return facts


def _observation(facts: dict[str, JsonValue], metric: str, kind: str) -> Observation:
    value = facts[metric]
    shown = f"{value:,}" if isinstance(value, int | float) else "withheld"
    level, naics = str(facts["area_type"]), facts["naics"]
    identifiers = {_AREA_IDS[level]: str(facts["area_code"])} if level in _AREA_IDS else {}
    if naics:
        identifiers["naics_code"] = str(naics)
    band = facts.get("firm_age") or facts.get("firm_employees")
    words = metric.replace("_", " ")
    return Observation(
        id=(
            f"{PROVIDER}:{kind}:{metric}:{facts['year']}:{level}:{facts['area_code']}:"
            f"{naics or 'all'}"
        ),
        provider=PROVIDER,
        title=(
            f"{facts['industry']} in {facts['area_name']}{f', {band}' if band else ''}: "
            f"{words} {shown} ({facts['year']})"
        ),
        metric=words,
        value=value,
        unit=next(unit for unit in ("percent", "jobs", "locations", "firms") if unit in metric),
        url=str(facts["new_firms_source_url" if metric.startswith("new_firm") else "source_url"]),
        identifiers=identifiers,
        dimensions={
            "area": facts["area_name"],
            "industry": facts["industry"],
            "year": facts["year"],
        }
        | ({"band": band} if band else {}),
        attributes=facts,
    )


def _result(
    data: Mapping[str, object],
    items: Iterable[Primitive],
    notes: list[str],
    years: tuple[int, int],
    tables: list[Table],
    page: Page,
) -> AdapterResult:
    year, newest = years
    lag = f"Year {year} covers March {year - 1} to March {year}. The newest published is {newest}."
    return AdapterResult(
        data=cast(
            JsonValue,
            {
                **data,
                "year": year,
                "newest_year": newest,
                "file_date": tables[0].file_date,
                "note": " ".join([lag, *(note for note in notes if note)]),
            },
        ),
        primitives=list(items),
        source_urls=[table.url for table in tables],
        page=page,
        cache_ttl_seconds=_CACHE_SECONDS,
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [BusinessDynamicsAdapter(settings, http)]
