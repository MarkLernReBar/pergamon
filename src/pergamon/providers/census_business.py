"""Business counts by industry, place and size from the U.S. Census Bureau.

County Business Patterns counts business locations (establishments) with paid employees.
Statistics of U.S. Businesses counts firms, which can own many locations. Both leave out
businesses with no employees, and both leave out any count under 3. Neither names a company.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import unicodedata
import zipfile
import zlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from functools import cache
from importlib import resources
from itertools import zip_longest
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway
from pergamon.primitives import Entity, Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, read_file

PROVIDER = "census-business-counts"
HOSTS = ("www2.census.gov",)
_ROOT = "https://www2.census.gov/programs-surveys"
_REFERENCE = f"{_ROOT}/cbp/technical-documentation/reference"
_YEAR = 2023
_CBP = f"{_ROOT}/cbp/datasets/{_YEAR}"

_NAICS_URL = f"{_REFERENCE}/naics-descriptions/naics2017.txt"
# The 2022 lists match every 2023 county and metro. The 2017 lists miss Connecticut and others.
_COUNTY_URL = f"{_REFERENCE}/state-county-geography-reference/georef22.txt"
_METRO_URL = f"{_REFERENCE}/metro-area-geography-reference/msa_county_reference22.txt"
_LOCATION_URLS = {
    "us": f"{_CBP}/cbp23us.zip",
    "state": f"{_CBP}/cbp23st.zip",
    "county": f"{_CBP}/cbp23co.zip",
    "metro": f"{_CBP}/cbp23msa.zip",
    "zip": f"{_CBP}/zbp23detail.zip",
}
_ZIP_TOTALS_URL = f"{_CBP}/zbp23totals.zip"
_FIRM_URLS = {
    2021: f"{_ROOT}/susb/datasets/2021/us_state_6digitnaics_2021.txt",
    2022: f"{_ROOT}/susb/tables/2022/us_state_6digitnaics_2022.txt",
    2023: f"{_ROOT}/susb/tables/2023/us_state_6digitnaics_2023.txt",
}
# Firm files pass the response limit, so they must arrive in parts. Some of the publisher's cached
# copies ignore a request for a part and send everything. This ending gets a separate cached copy
# of the same file, and that one serves parts.
_IN_PARTS = "?part=0"
_MAX_DOWNLOAD = 100_000_000
_MAX_UNZIPPED = 800_000_000
_CHUNK = 4_194_304
_CACHE_SECONDS = 604_800

# Smallest headcount, column suffix, label.
_BANDS = (
    (0, "<5", "under 5"),
    (5, "5_9", "5 to 9"),
    (10, "10_19", "10 to 19"),
    (20, "20_49", "20 to 49"),
    (50, "50_99", "50 to 99"),
    (100, "100_249", "100 to 249"),
    (250, "250_499", "250 to 499"),
    (500, "500_999", "500 to 999"),
    (1000, "1000", "1,000 or more"),
)
_BAND_COLUMNS = tuple(f"n{suffix}" for _, suffix, _ in _BANDS)
_LOCATION_COLUMNS: dict[str, tuple[str, ...]] = {
    "us": ("lfo", "emp_nf", "emp", "ap_nf", "ap"),
    "state": ("fipstate", "lfo", "emp_nf", "emp", "ap_nf", "ap"),
    "county": ("fipstate", "fipscty", "emp_nf", "emp", "ap_nf", "ap"),
    "metro": ("msa", "emp_nf", "emp", "ap_nf", "ap"),
    "zip": ("zip", "name", "stabbr", "cty_name"),
}
# The size codes change between years. The words after the number do not.
_FIRM_SIZES = {
    "Total": ("all sizes", True),
    "<5": ("under 5", False),
    "5-9": ("5 to 9", False),
    "10-19": ("10 to 19", False),
    "20-99": ("20 to 99", False),
    "100-499": ("100 to 499", False),
    "500+": ("500 or more", False),
    "<20": ("under 20", True),
    "<500": ("under 500", True),
}
_FIRM_COLUMNS = (
    "STATE",
    "NAICS",
    "FIRM",
    "ESTB",
    "EMPL",
    "EMPLFL_N",
    "PAYR",
    "PAYRFL_N",
    "ENTRSIZEDSCR",
)
# Each size on the left is the sum of the sizes on the right.
_FIRM_SUMS = (
    ("Total", ("<500", "500+")),
    ("<500", ("<20", "20-99", "100-499")),
    ("<20", ("<5", "5-9", "10-19")),
)
# How the last line of each text file starts. A copy that was cut short ends with something else.
_LAST_LINES = {
    _NAICS_URL: b'"99----",',
    _COUNTY_URL: b'"56","999",',
    _METRO_URL: b'"49820",',
    **dict.fromkeys(_FIRM_URLS.values(), b"56,99,"),
}
_NOISE = {"G": "under 2 percent", "H": "2 to 5 percent", "J": "5 percent or more"}
_WITHHELD = "The Census Bureau withheld this value."
_NO_ZIP_JOBS = "This file has no jobs or payroll for one industry in a ZIP code. Try the county."

_STATES = {
    row.split(" ", 2)[0]: (row.split(" ", 2)[1], row.split(" ", 2)[2])
    for row in (
        "AL 01 Alabama|AK 02 Alaska|AZ 04 Arizona|AR 05 Arkansas|CA 06 California|"
        "CO 08 Colorado|CT 09 Connecticut|DE 10 Delaware|DC 11 District of Columbia|"
        "FL 12 Florida|GA 13 Georgia|HI 15 Hawaii|ID 16 Idaho|IL 17 Illinois|IN 18 Indiana|"
        "IA 19 Iowa|KS 20 Kansas|KY 21 Kentucky|LA 22 Louisiana|ME 23 Maine|MD 24 Maryland|"
        "MA 25 Massachusetts|MI 26 Michigan|MN 27 Minnesota|MS 28 Mississippi|MO 29 Missouri|"
        "MT 30 Montana|NE 31 Nebraska|NV 32 Nevada|NH 33 New Hampshire|NJ 34 New Jersey|"
        "NM 35 New Mexico|NY 36 New York|NC 37 North Carolina|ND 38 North Dakota|OH 39 Ohio|"
        "OK 40 Oklahoma|OR 41 Oregon|PA 42 Pennsylvania|RI 44 Rhode Island|SC 45 South Carolina|"
        "SD 46 South Dakota|TN 47 Tennessee|TX 48 Texas|UT 49 Utah|VT 50 Vermont|VA 51 Virginia|"
        "WA 53 Washington|WV 54 West Virginia|WI 55 Wisconsin|WY 56 Wyoming"
    ).split("|")
}
_FIPS = {fips: (code, name) for code, (fips, name) in _STATES.items()}
_STATE_FIPS = {
    key.casefold(): fips for code, (fips, name) in _STATES.items() for key in (code, name)
}
_SECTORS = {"31": "31-33", "44": "44-45", "48": "48-49"}
_SECTOR_OF = {
    "31": "31-33",
    "32": "31-33",
    "33": "31-33",
    "44": "44-45",
    "45": "44-45",
    "48": "48-49",
    "49": "48-49",
}

# Words with one meaning here. Each line is read as its first word, in queries and in industry
# names. Whole industries are in data/census_business_words.json.
_SAME_WORDS = {
    word: line.split()[0]
    for line in (
        "auto automobile automotive car",
        "bike bicycle",
        "broker brokerage",
        "candy confectionery",
        "catering caterer",
        "cleaning cleaner",
        "clothing clothes",
        "consulting consultant",
        "contractor contracting",
        "dealer dealership",
        "dental dentist dentistry",
        "doctor physician",
        "home house",
        "installation installer",
        "lab laboratory",
        "landscaping landscape landscaper",
        "lawyer attorney",
        "manufacturer factory maker manufacturing",
        "music musical",
        "painting painter",
        "photography photographer",
        "plumbing plumber",
        "remodeling remodel remodeler renovation renovator",
        "roofing roof roofer",
        "shoe footwear",
        "shop outlet retailer showroom store",
        "therapy therapist",
        "training trainer",
        "tutoring tutor",
        "tv television",
        "veterinary vet veterinarian",
        "warehouse warehousing",
        "wholesaler distributor supplier wholesale",
    )
    for word in line.split()
}
_SMALL_WORDS = {
    *("a", "an", "and", "are", "by", "for", "how", "in", "is", "many", "of", "on", "or", "other"),
    *("the", "there", "to", "what", "with"),
}
# Words that do not change what the business does.
_LOOSE_WORDS = {
    *("agency", "business", "center", "clinic", "company", "facility", "firm", "office", "place"),
    *("practice", "provider", "service", "specialist", "commercial", "residential", "local"),
    *("small", "independent", "family", "professional", "custom", "licensed", "luxury", "24"),
    *("group", "hour", "kid", "parlor", "sale", "studio"),
}
# Words that narrow the kind of business, with the first digits of the codes they fit. Any code
# there counts as holding the word. No other code does unless its name has the word.
_TRADES = ("23", "5617", "562", "811")
_KINDS: dict[str, tuple[str, ...]] = {
    "builder": ("23",),
    "contractor": ("23", "5616", "5617", "562"),
    **dict.fromkeys(("installation", "maintenance", "repair"), (*_TRADES, "5616")),
    **dict.fromkeys(("removal", "replacement", "upgrade"), _TRADES),
    **dict.fromkeys(("emergency", "home"), _TRADES),
    "mobile": ("5617", "722330", "811", "812"),
    "online": ("4541",),
    "used": ("423", "441", "4533"),
    "shop": ("311811", "323", "3323", "337110", "44", "45", "561622", "722", "811", "812"),
    "dealer": ("42", "44", "45"),
    "supply": ("42", "44", "45"),
    "wholesaler": ("42",),
    "manufacturer": ("31", "32", "33"),
    "consulting": ("52", "54"),
    "lab": ("339116", "541380", "6215"),
    **dict.fromkeys(("leasing", "rental"), ("531", "532")),
}
_SELLS = {"dealer", "leasing", "manufacturer", "rental", "shop", "supply", "wholesaler"}
# In a phrase that ends in one of these, the words before it rarely change the business. A wedding
# photographer is a photographer. A food bank is not a bank.
_HEADS = {
    *("accountant", "accounting", "advertising", "bakery", "bookstore", "brewery", "butcher"),
    *("cafe", "carpenter", "catering", "church", "clinic", "daycare", "deli", "dental"),
    *("distillery", "electrician", "florist", "grocery", "gym", "hotel", "insurance", "law"),
    *("lawyer", "lender", "marketing", "mover", "museum", "painting", "pharmacy", "photography"),
    *("plumbing", "preschool", "psychologist", "recruiting", "remodeling", "restaurant"),
    *("roofing", "staffing", "surgeon", "taxi", "therapy", "trucking", "tutoring", "veterinary"),
    "winery",
}
_SERVICES = ("2", "48", "49", "5", "6", "7", "8")
# Words in an industry name that say nothing about which business it is.
_PLAIN_WORDS = {
    *("activity", "all", "center", "construction", "contractor", "dealer", "facility", "general"),
    *("industry", "manufacturer", "merchant", "miscellaneous", "office", "processing", "product"),
    *("production", "related", "retail", "service", "shop", "specialty", "trade"),
    "wholesaler",
}
# The kind of goods. Medical Equipment is not the medical business.
_GOODS = frozenset(
    ("accessory", "apparatus", "equipment", "instrument", "machinery", "material", "part")
) | {"supply", "system"}
_ODD_PLURALS = {
    "buses": "bus",
    "cookies": "cookie",
    "delis": "deli",
    "gases": "gas",
    "glasses": "eyeglass",
    "movies": "movie",
    "pies": "pie",
    "smoothies": "smoothie",
    "securities": "securities",
    "taxis": "taxi",
}

_NOTE_LOCATIONS = (
    "A location is one place of business with paid employees. One company can have many. "
    "Businesses with no employees are not counted. The source does not name the businesses."
)
_NOTE_SMALL = "The Census Bureau does not publish a count under 3."
_NOT_COVERED = (
    "Farms, railroads, the Postal Service, private households and most government offices are not "
    "covered."
)
_NOTE_FIRMS = (
    "A firm is a whole company. Its size is all its US employees in every industry and state. "
    "Locations, employees and payroll cover only this industry and area. A firm active in two "
    "states or two industries counts once in each, so do not add areas or industries together. "
    "Rows marked overlaps_other_rows repeat firms from other rows. Businesses with no employees "
    "are not counted. The source does not name the firms."
)

Area = Literal["zip", "county", "metro", "state"]
_AREA_WORDS = {
    "zip": "ZIP code",
    "county": "county",
    "metro": "metro area",
    "state": "state",
    "us": "country",
}
_AREA_IDS = {"zip": "zip_code", "county": "county_fips", "metro": "cbsa_code", "state": "state"}


def _naics(value: object) -> object:
    if not isinstance(value, str) or not (text := value.strip()):
        return value
    if text in _SECTORS.values() or re.fullmatch(r"[1-9]\d{1,5}", text):
        return text
    raise ValueError("Use 2 to 6 digits, such as 621210, or a sector such as 31-33")


def _state(value: object) -> object:
    if not isinstance(value, str):
        return value
    code = value.strip().upper()
    if code not in _STATES:
        raise ValueError(
            "Use the two-letter code of a US state or DC. Puerto Rico and the island areas are "
            "not in these files"
        )
    return code


_NAICS_HELP = (
    "Industry code (2017 NAICS) with 2 to 6 digits, such as 621210 for dentists or 31-33 for all "
    "manufacturing. Find it with industries.search."
)
_LIMIT_HELP = "How many rows to return."
_OFFSET_HELP = "Rows to skip. Pass next_cursor from the last page."


class IndustrySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(
        min_length=2,
        max_length=100,
        description="Plain words such as dentist or machine shops, or the start of a NAICS code.",
    )
    digits: Literal[2, 3, 4, 5, 6] | None = Field(
        default=None,
        description="Keep codes of this length. 2 is broadest and 6 is most exact.",
    )
    limit: int = Field(default=20, ge=1, le=100, description=_LIMIT_HELP)
    offset: int = Field(default=0, ge=0, le=5_000, description=_OFFSET_HELP)


class LocationCount(BaseModel, extra="forbid", str_strip_whitespace=True):
    naics: str | None = Field(
        default=None, max_length=6, description=f"{_NAICS_HELP} Leave out for all industries."
    )
    zip: str | None = Field(default=None, pattern=r"^\d{5}$", description="One 5-digit ZIP code.")
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="One county, by name such as Harris County, TX or by 5-digit FIPS code.",
    )
    metro: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description=(
            "One metro area or smaller micro area, by city such as Houston, TX or by 5-digit CBSA "
            "code."
        ),
    )
    state: str | None = Field(
        default=None,
        max_length=2,
        description="One two-letter state, such as TX. Leave out every area for the whole US.",
    )

    _check_naics = field_validator("naics", mode="before")(_naics)
    _check_state = field_validator("state", mode="before")(_state)

    @model_validator(mode="after")
    def _one_area(self) -> LocationCount:
        if sum(v is not None for v in (self.zip, self.county, self.metro, self.state)) > 1:
            raise ValueError(
                "Use only one of zip, county, metro or state. Add the state to a county or metro "
                "name, such as Harris County, TX"
            )
        return self


class TopAreas(BaseModel, extra="forbid", str_strip_whitespace=True):
    naics: str = Field(max_length=6, description=_NAICS_HELP)
    area: Area = Field(description="The kind of area to rank.")
    state: str | None = Field(
        default=None,
        max_length=2,
        description="Rank only areas in this two-letter state. Metros that cross into it are kept.",
    )
    min_employees: Literal[5, 10, 20, 50, 100, 250, 500, 1000] | None = Field(
        default=None,
        description="Count only locations with at least this many employees.",
    )
    limit: int = Field(default=20, ge=1, le=200, description=_LIMIT_HELP)
    offset: int = Field(default=0, ge=0, le=50_000, description=_OFFSET_HELP)

    _check_naics = field_validator("naics", mode="before")(_naics)
    _check_state = field_validator("state", mode="before")(_state)

    @model_validator(mode="after")
    def _state_ranks_smaller_areas(self) -> TopAreas:
        if self.area == "state" and self.state:
            raise ValueError(
                "Leave out state to rank states. For one state use establishments.count"
            )
        return self


class FirmSizes(BaseModel, extra="forbid", str_strip_whitespace=True):
    naics: str | None = Field(
        default=None, max_length=6, description=f"{_NAICS_HELP} Leave out for all industries."
    )
    state: str | None = Field(
        default=None,
        max_length=2,
        description="One two-letter state, such as TX. Leave out for the whole US.",
    )
    year: Literal[2021, 2022, 2023] = Field(
        default=2023,
        description="Data year. 2023 is the newest. Only 2022 also has sales (receipts).",
    )

    _check_naics = field_validator("naics", mode="before")(_naics)
    _check_state = field_validator("state", mode="before")(_state)


@dataclass(frozen=True, slots=True)
class Table:
    """One zipped text file, kept zipped. A full read of the largest takes under a second."""

    zipped: bytes
    member: str
    columns: tuple[str, ...]
    url: str
    modified: datetime | None

    @property
    def file_date(self) -> str | None:
        return self.modified.date().isoformat() if self.modified else None

    def rows(self, needle: bytes) -> Iterator[dict[str, str]]:
        """Decode only the lines that hold ``needle``."""
        lines: list[str] = []
        with zipfile.ZipFile(io.BytesIO(self.zipped)) as archive, archive.open(self.member) as raw:
            tail = b""
            while piece := raw.read(_CHUNK):
                block = tail + piece
                cut = block.rfind(b"\n") + 1
                lines.extend(_lines(block[:cut], needle))
                tail = block[cut:]
            lines.extend(_lines(tail, needle))
        width = len(self.columns)
        for row in csv.reader(lines):
            if len(row) != width:
                raise UpstreamError(f"{PROVIDER} sent a row with the wrong number of columns")
            yield dict(zip(self.columns, row, strict=True))


@dataclass(frozen=True, slots=True)
class Industry:
    naics: str
    name: str
    padded: str

    @property
    def digits(self) -> int:
        return 2 if "-" in self.naics else len(self.naics)


@dataclass(frozen=True, slots=True)
class Place:
    """A county or metro area. A metro can cross into several states."""

    name: str
    states: frozenset[str]


_ALL_INDUSTRIES = Industry("", "All industries", "------")


def _lines(block: bytes, needle: bytes) -> Iterator[str]:
    at = block.find(needle)
    while at >= 0:
        start = block.rfind(b"\n", 0, at) + 1
        end = block.find(b"\n", at)
        end = len(block) if end < 0 else end
        yield block[start:end].decode("latin-1")
        at = block.find(needle, end)


def _require(columns: Iterable[str], needed: Iterable[str], url: str) -> None:
    held = set(columns)
    for name in needed:
        if name not in held:
            raise UpstreamError(f"{PROVIDER} file {url} no longer has the column {name}")


def _open_table(file: BulkFile, needed: tuple[str, ...], example: bytes) -> Table:
    try:
        with zipfile.ZipFile(io.BytesIO(file.content)) as archive:
            info = archive.infolist()[0]
            if info.file_size > _MAX_UNZIPPED:
                raise UpstreamError(f"{PROVIDER} file {file.source_url} is too large unzipped")
            if archive.testzip():
                raise zipfile.BadZipFile
            with archive.open(info) as raw:
                header, first = raw.readline(), raw.readline()
    except (zipfile.BadZipFile, zlib.error, EOFError, IndexError, RuntimeError, ValueError) as exc:
        raise UpstreamError(
            f"{PROVIDER} sent a damaged file or one that is not a ZIP: {file.source_url}"
        ) from exc
    columns = tuple(next(csv.reader([header.decode("latin-1")]), []))
    _require(columns, needed, file.source_url)
    # Lines are found by their text. Different quoting would find nothing and look like zero.
    if example not in first:
        raise UpstreamError(f"{PROVIDER} changed the layout of {file.source_url}")
    return Table(file.content, info.filename, columns, file.source_url, file.modified)


def _zip_text(file: BulkFile) -> BulkFile:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        archive.writestr("table.txt", file.content)
    return BulkFile(held.getvalue(), file.source_url, file.fetched_at, file.modified)


def _check_end(file: BulkFile, url: str) -> None:
    last = (file.content[-1_000:].splitlines(keepends=True) or [b""])[-1]
    if url in _LAST_LINES and not (last.startswith(_LAST_LINES[url]) and last.endswith(b"\n")):
        raise UpstreamError(f"{PROVIDER} sent {url} cut short or in a new order")


def _reference(file: BulkFile, needed: tuple[str, ...]) -> list[dict[str, str]]:
    # The publisher's place names have half of a UTF-8 letter, as in Do\xb1a Ana for Doña Ana.
    text = file.content.replace(b"\xb1", b"\xf1").decode("cp1252", "replace")
    reader = csv.DictReader(io.StringIO(text))
    _require(reader.fieldnames or (), needed, file.source_url)
    return list(reader)


def _read_industries(file: BulkFile) -> dict[str, Industry]:
    found: dict[str, Industry] = {}
    for row in _reference(file, ("NAICS", "DESCRIPTION")):
        padded = row["NAICS"].strip()
        code = padded.rstrip("-/")
        if code:
            code = _SECTORS.get(code, code)
            found[code] = Industry(code, row["DESCRIPTION"].strip(), padded)
    return found


def _read_counties(file: BulkFile) -> dict[str, Place]:
    return {
        row["fipstate"] + row["fipscty"]: Place(row["county_name"], frozenset({row["fipstate"]}))
        for row in _reference(file, ("fipstate", "fipscty", "county_name"))
    }


def _read_metros(file: BulkFile) -> dict[str, Place]:
    names: dict[str, str] = {}
    states: dict[str, set[str]] = {}
    for row in _reference(file, ("msa", "msa_name", "fipstate")):
        names[row["msa"]] = row["msa_name"]
        states.setdefault(row["msa"], set()).add(row["fipstate"])
    return {code: Place(name, frozenset(states[code])) for code, name in names.items()}


_PLACE_FILES = {"county": (_COUNTY_URL, _read_counties), "metro": (_METRO_URL, _read_metros)}


def _number(value: str | None) -> int | None:
    return int(value) if value and re.fullmatch(r"-?\d+", value) else None


def _published(row: dict[str, str], column: str, flag: str) -> int | None:
    """Read a number only when its flag says it was published. A withheld one is written as 0."""
    return _number(row.get(column)) if row.get(flag) in _NOISE else None


def _dollars(thousands: int | None) -> int | None:
    return None if thousands is None else thousands * 1000


def _bands(row: dict[str, str]) -> list[int | None]:
    return [_number(row[column]) for column in _BAND_COLUMNS]


def _locations(row: dict[str, str]) -> int:
    found = _number(row["est"])
    if found is None:
        raise UpstreamError(f"{PROVIDER} sent a row with no location count")
    return found


def _fill(total: int, counts: list[int | None]) -> list[int | None]:
    """Fill in withheld counts when the total leaves one answer. Each of them is 0, 1 or 2."""
    left = total - sum(count or 0 for count in counts)
    lowest = max(0, left - 2 * (counts.count(None) - 1))
    only = lowest if lowest == min(2, left) else None
    return [only if count is None else count for count in counts]


def _at_least(row: dict[str, str], minimum: int | None) -> tuple[int, int]:
    """The fewest and the most locations at or above a size that the published numbers allow."""
    total = _locations(row)
    if minimum is None:
        return total, total
    bands = _bands(row)
    unplaced = max(total - sum(band or 0 for band in bands), 0)
    first = next(i for i, (low, _, _) in enumerate(_BANDS) if low >= minimum)
    known = sum(band or 0 for band in bands[first:])
    # A withheld band holds 0, 1 or 2 locations, so the smaller bands can hide only so many.
    fewest = known + max(0, unplaced - 2 * bands[:first].count(None))
    return fewest, known + min(unplaced, 2 * bands[first:].count(None))


def _firm_rows(table: Table, state: str | None, industry: Industry) -> dict[str, dict[str, str]]:
    fips = _STATES[state][0] if state else "00"
    naics = industry.naics or "--"
    found = {}
    for row in table.rows(f"{fips},{naics},".encode()):
        if row["STATE"] != fips or row["NAICS"] != naics:
            continue
        size = row["ENTRSIZEDSCR"].split(":")[-1].strip()
        if size not in _FIRM_SIZES:
            raise UpstreamError(f"{PROVIDER} added a firm size this reader does not know")
        found[size] = row
    return found


def _firm_count(row: dict[str, str]) -> int:
    found = _number(row["FIRM"])
    if found is None:
        raise UpstreamError(f"{PROVIDER} sent a row with no firm count")
    return found


def _fill_firms(published: dict[str, int]) -> dict[str, int | None]:
    known = {size: published.get(size) for size in _FIRM_SIZES}
    for whole, parts in _FIRM_SUMS:
        total = known[whole]
        if total is not None:
            known.update(zip(parts, _fill(total, [known[part] for part in parts]), strict=True))
    return known


def _between(low: int, high: int) -> str:
    return f"{low:,}" if low == high else f"{low:,} to {high:,}"


@dataclass(frozen=True, slots=True)
class Ranked:
    """One area with the fewest and the most locations it can have."""

    fewest: int
    most: int
    code: str
    row: dict[str, str]


def _in_state(state: str, code: str, row: dict[str, str], places: dict[str, Place]) -> bool:
    if "stabbr" in row:
        return row["stabbr"] == state
    fips = _STATES[state][0]
    if "fipstate" in row:
        return row["fipstate"] == fips
    return code in places and fips in places[code].states


def _rank(
    found: list[tuple[str, dict[str, str]]], options: TopAreas, places: dict[str, Place]
) -> tuple[list[Ranked], tuple[int, int], int]:
    """Areas in order, the locations tied to no area, and how many areas may have a few."""
    ranked: list[Ranked] = []
    low = high = hidden = 0
    for code, row in found:
        nowhere = options.area == "zip" and code == "99999"
        if options.state and not nowhere and not _in_state(options.state, code, row, places):
            continue
        fewest, most = _at_least(row, options.min_employees)
        # These rows hold locations the Census Bureau could not place in one area.
        if nowhere or (options.area == "county" and code.endswith("999")):
            low, high = low + fewest, high + most
        elif fewest:
            ranked.append(Ranked(fewest, most, code, row))
        elif most:
            hidden += 1
    ranked.sort(key=lambda item: (-item.fewest, -_locations(item.row), item.code))
    return ranked, (low, high), hidden


def _areas_note(
    options: TopAreas, page: list[Ranked], no_area: tuple[int, int], hidden: int
) -> str:
    note = (
        f"{_NOTE_LOCATIONS} {_NOTE_SMALL} An area with only 1 or 2 locations in the industry is "
        "missing from this list."
    )
    if any(item.most > item.fewest for item in page):
        note += (
            " Where is_minimum is true, the real count is between locations and could_be_up_to. "
            "The rank uses locations."
        )
    if options.min_employees and options.area != "zip":
        note += " Total employees and payroll cover locations of all sizes."
    if hidden:
        note += f" Areas that may have a few, but whose counts are withheld: {hidden:,}."
    if no_area[1] and options.area == "zip" and options.state:
        note += (
            f" The US file also has {_between(*no_area)} such locations with no ZIP code or state. "
            f"Some may be in {_STATES[options.state][1]}."
        )
    elif no_area[1]:
        word = "one ZIP code" if options.area == "zip" else "one county"
        note += f" {_between(*no_area)} more locations are not tied to {word}."
    return note


def _count_note(row: dict[str, str]) -> str:
    note = _NOTE_LOCATIONS
    published = _bands(row)
    known = _fill(_locations(row), published)
    if None in published:
        note += f" {_NOTE_SMALL}"
    if known != published:
        note += " A size band with 0, 1 or 2 locations is worked out from the total."
    if None in known:
        note += " A withheld size band holds 0, 1 or 2."
    return note


def _singular(word: str) -> str:
    if word in _ODD_PLURALS:
        return _ODD_PLURALS[word]
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _split_words(text: str) -> list[str]:
    plain = unicodedata.normalize("NFKD", re.sub(r"['\u2018\u2019]", "", text.casefold()))
    found = re.findall(r"[a-z0-9]+", plain.encode("ascii", "ignore").decode())
    return [word for word in map(_singular, found) if word not in _SMALL_WORDS]


def _words(text: str) -> list[str]:
    return [_SAME_WORDS.get(word, word) for word in _split_words(text)]


@cache
def _everyday() -> tuple[tuple[frozenset[str], dict[str, str]], ...]:
    """Everyday words with the codes they mean, best first, and the official name of each code."""
    path = resources.files("pergamon.data").joinpath("census_business_words.json")
    return tuple(
        (frozenset(_words(phrase)), group["codes"])
        for group in json.loads(path.read_text(encoding="utf-8"))
        for phrase in group["words"]
    )


def _kinds(words: set[str], extra: set[str]) -> list[tuple[str, ...]]:
    """The first digits that each extra word about the kind of business allows."""
    # A tool rental shop is a rental business and not a shop.
    one = words & _KINDS.keys() <= {"shop"}
    return [_KINDS[word] for word in extra if word in _KINDS and (one or word != "shop")]


def _listed(words: set[str]) -> tuple[dict[str, str], list[str]] | None:
    """The codes everyday phrases give, best first, and the words that were left out."""
    held = [entry for entry in _everyday() if entry[0] <= words]
    plain = _LOOSE_WORDS | _KINDS.keys()
    held.sort(key=lambda entry: (-len(entry[0]), len(words & _KINDS.keys() - entry[0])))
    for phrase, codes in held:
        extra = words - phrase
        kinds = _kinds(words, extra)
        if extra <= plain and not (kinds and not codes):
            fit = {code: name for code, name in codes.items() if all(map(code.startswith, kinds))}
            if "shop" in extra:  # A vacuum shop sells first, and repairs or makes second.
                later = ("32", "33", "81")
                fit = dict(sorted(fit.items(), key=lambda item: item[0].startswith(later)))
            if fit or not codes:
                return fit, sorted(extra)
    return None


def _shared(words: set[str]) -> tuple[dict[str, str], list[str]] | None:
    """The codes that several everyday phrases have in common, such as sushi and restaurant."""
    plain = _LOOSE_WORDS | _KINDS.keys()
    topics = [entry for entry in _everyday() if entry[0] <= words - plain and entry[1]]
    topics = [entry for entry in topics if not any(entry[0] < other for other, _ in topics)]
    extra = words.difference(*(phrase for phrase, _ in topics))
    if extra <= plain:
        needed = [tuple(codes) for _, codes in topics] + _kinds(words, extra)
        both = {c: name for _, codes in topics for c, name in codes.items()}
        if fit := {c: name for c, name in both.items() if all(map(c.startswith, needed))}:
            return fit, sorted(extra)
    return None


def _last_words(words: list[str]) -> tuple[dict[str, str], list[str]] | None:
    """The codes for the end of a phrase, such as tile installation in bathroom tile installation.

    One word is enough only when it settles the kind of business. A data broker is not a broker.
    """
    plain = _LOOSE_WORDS | _KINDS.keys()
    pairs = [phrase for phrase, _ in _everyday() if len(phrase - plain) > 1 and phrase <= {*words}]
    for start in range(1, len(words)):
        before, end = words[:start], words[start:]
        topic = set(end) - plain
        settled = len(topic) > 1 or not (_KINDS.keys() | _HEADS).isdisjoint(end)
        # A mini golf course is not a golf course.
        split = any(not pair.isdisjoint(before) for pair in pairs)
        if (
            (topic or "clinic" in end)
            and settled
            and not split
            and {"home", "online", "used"}.isdisjoint(before)
        ):
            if (entry := _listed(set(end))) and entry[0]:
                return entry[0], [*before, *entry[1]]
    return None


@cache
def _name_words(name: str) -> tuple[frozenset[str], frozenset[str], tuple[frozenset[str], ...]]:
    """The words of an industry name, its goods, and each item of a name that lists several."""
    # An excluded business is not part of the industry.
    words = frozenset(_words(re.sub(r"\(except[^)]*\)", " ", name)))
    plain = re.sub(r"\([^)]*\)", " ", name)
    items = [frozenset(_words(i)) - _PLAIN_WORDS for i in re.split(r",|\band\b", plain)]
    return words, _GOODS.intersection(_words(plain)), tuple(item for item in items if item - _GOODS)


def _same_business(words: set[str], name: str) -> bool:
    """Whether the words cover the whole name, or one whole item of a name that lists several."""
    _, goods, items = _name_words(name)
    return goods <= words and any(item <= words for item in items)


def _by_code(industries: dict[str, Industry], text: str) -> tuple[list[Industry], str]:
    sector = _SECTOR_OF.get(text[:2])
    whole = text in _SECTORS.values() or (len(text) == 2 and sector is not None)
    found = [
        item
        for item in industries.values()
        if (_SECTOR_OF.get(item.naics[:2]) == sector if whole else item.naics.startswith(text))
    ]
    found.sort(key=lambda item: (item.digits, item.naics))
    return found, "" if found else f" No industry has the code {text}. {_NOT_COVERED}"


def _named(industries: dict[str, Industry], words: Iterable[str]) -> list[Industry]:
    """Industries with every word in the name, best first."""
    wanted = set(words)

    def closeness(item: Industry) -> tuple[bool, int, int, str]:
        whole = _same_business(wanted, item.name)
        return not whole, len(_name_words(item.name)[0]), -item.digits, item.naics

    found = [item for item in industries.values() if wanted <= _name_words(item.name)[0]]
    return sorted(found, key=closeness) if wanted else []


def _match(industries: dict[str, Industry], words: list[str]) -> tuple[list[Industry], list[str]]:
    """Industries that mean the words, best first, and the words that were left out."""
    named = _named(industries, words)
    entry = _listed(set(words)) or _shared(set(words))
    if entry or (not named and (entry := _last_words(words))):
        codes, extra = entry
        # A code with another name is a different industry, so the list no longer fits it.
        fit = [
            item for code in codes if (item := industries.get(code)) and item.name == codes[code]
        ]
        if set(extra) - {"service"}:
            fit = [i for i in named if _same_business(set(words), i.name)] + fit
        return list(dict.fromkeys([*fit, *(named if codes else [])])), extra
    subject = [word for word in words if word not in _LOOSE_WORDS and word not in _KINDS]
    sells = not _SELLS.isdisjoint(words)
    if named and (len(subject) > 1 or sells or _same_business(set(words), named[0].name)):
        return named, []
    # A kind of business can show in the code and not in the name.
    kinds = [_KINDS[word] for word in words if word in _KINDS]
    if "service" in words:
        kinds.append(_SERVICES)
    named = [i for i in _named(industries, subject) if all(map(i.naics.startswith, kinds))]
    if named and (len(subject) > 1 or _same_business(set(subject), named[0].name)):
        return named, [word for word in words if word not in subject]
    return [], []


def _match_each(
    industries: dict[str, Industry], parts: list[list[str]]
) -> tuple[list[Industry], list[str]]:
    """Match each business in a list such as hair and nail salons, where salons fits both."""
    found: list[list[Industry]] = []
    left: list[str] = []
    last = parts[-1]
    # A bar and restaurant supply store is not a bar.
    alone = last[-1] not in _SELLS
    for part in parts:
        shared = [*part, last[-1]] if len(last) > 1 and part is not last else part
        items, extra = _match(industries, shared)
        if not items and alone:
            items, extra = _match(industries, part)
        if not items and part is last and len(last) > 1 and last[-1] not in _KINDS:
            return [], []
        found.append(items)
        left += extra if items else part
    # The best code of each business comes before the second best of any.
    ranked = [item for row in zip_longest(*found) for item in row if item]
    return list(dict.fromkeys(ranked)), left


def _hints(industries: dict[str, Industry], typed: list[str]) -> list[str]:
    """The best code for each phrase or word that fits only some of the words."""
    words = {_SAME_WORDS.get(word, word) for word in typed}
    held = {phrase: next(iter(codes)) for phrase, codes in _everyday() if codes and phrase < words}
    hints = {p: code for p, code in held.items() if not any(p < other for other in held)}
    for word in words.difference(*held):
        named = _named(industries, [word])
        if named and (len(words) == 1 or _same_business({word}, named[0].name)):
            hints[frozenset({word})] = named[0].naics
    return [
        f"{' '.join(w for w in typed if _SAME_WORDS.get(w, w) in phrase)} "
        f"({code} {industries[code].name})"
        for phrase, code in hints.items()
        if code in industries and phrase - _LOOSE_WORDS - _KINDS.keys()
    ]


def _by_words(industries: dict[str, Industry], text: str) -> tuple[list[Industry], str]:
    place = re.fullmatch(r"(?i)(.+?)\s(?:in|near)\s(.+)", text)
    if place and any(not _named(industries, [w]) and not _listed({w}) for w in _words(place[2])):
        text = place[1]
    typed = _split_words(text)
    words = list(dict.fromkeys(_words(text)))
    parts = [part for item in re.split(r"(?i)[,/&+]|\band\b", text) if (part := _words(item))]
    entry = _listed(set(words))
    found: list[Industry] = []
    left: list[str] = []
    if len(parts) > 1 and not entry:
        found, left = _match_each(industries, parts)
        named = _named(industries, words)
        # Bed and breakfast is one business.
        whole = named and _name_words(named[0].name)[0] - _PLAIN_WORDS <= set(words)
        if named and (whole or not found or set(left) - _LOOSE_WORDS - _KINDS.keys()):
            found, left = named, []
    if not found:
        found, left = _match(industries, words)
    if entry and not entry[0]:
        return found, f" {_NOT_COVERED}"
    if found:
        unused = ", ".join(word for word in typed if _SAME_WORDS.get(word, word) in left)
        note = f" These words are not part of the match: {unused}." if unused else ""
        if not set(words) <= _name_words(found[0].name)[0]:
            note += " A code can also cover other kinds of business, so read its name."
        return found, note
    note = " No industry name matches. "
    if hints := _hints(industries, typed):
        return [], f"{note}Some of the words fit these, so check them first: {', '.join(hints)}."
    return [], f"{note}Try a broader word for what the business does."


def _search(
    industries: dict[str, Industry], options: IndustrySearch
) -> tuple[list[tuple[Industry, list[str]]], str]:
    """Matching industries, best first, each with any broader codes that mean the same thing."""
    plain = re.sub(r"(?i)\b(?:naics|sector|codes?|number|industry)\b", " ", options.query).strip(
        " :#."
    )
    code = re.fullmatch(r"[\d-]{2,}", plain) or re.search(r"(?<!\d)\d{6}(?!\d)", plain)
    found, note = _by_code(industries, code[0]) if code else _by_words(industries, plain)
    if options.digits:
        kept = [item for item in found if item.digits == options.digits]
        if found and not kept:
            note += f" Matches with codes of another length: {len(found):,}."
        return [(item, []) for item in kept], note
    joined: dict[str, list[str]] = {}
    for item in found:
        same = [item.naics]
        # An industry with one child of the same name is the same group of businesses.
        while child := _only_child(industries, same[-1]):
            same.append(child)
        while _only_child(industries, same[0][:-1]) == same[0]:
            same.insert(0, same[0][:-1])
        joined.setdefault(same.pop(), same)
    rows = [(industries[naics], same) for naics, same in joined.items()]
    if code:
        rows.sort(key=lambda row: (row[0].digits, row[0].naics))
    return rows, note


def _only_child(industries: dict[str, Industry], naics: str) -> str | None:
    if naics not in industries or "-" in naics:
        return None
    children = [code for d in "0123456789" if (code := naics + d) in industries]
    if len(children) == 1 and industries[children[0]].name == industries[naics].name:
        return children[0]
    return None


def _find_place(text: str, level: str, places: Mapping[str, Place]) -> str:
    """The code of a county or metro area, from the code itself or from a name."""
    area = _AREA_WORDS[level]
    if text in places:
        return text
    found = [] if text.isdigit() else _places_named(text, level, places)
    if len(found) == 1:
        return found[0]
    if found:
        choices = ", ".join(f"{places[code].name} ({code})" for code in found[:12])
        more = f" and {len(found) - 12:,} more" if len(found) > 12 else ""
        raise InvalidOptions(
            f"{text} fits more than one {area}: {choices}{more}. Use one code or add the state"
        )
    example = "Harris County, TX" if level == "county" else "Houston, TX"
    moved = (
        "They use 2022 boundaries, so Connecticut has planning regions and some metro codes "
        "changed. "
    )
    raise InvalidOptions(
        f"{text} is not a {area} in the 2023 files. "
        f"{moved if text.isdigit() or re.search(r'(?i)connecticut|, *ct$', text) else ''}"
        f"Use a name such as {example}, or list codes with establishments.top_areas"
    )


def _place_words(name: str) -> list[str]:
    same = {"saint": "st", "co": "county"}
    return [same.get(word, word) for word in _split_words(name)]


def _places_named(text: str, level: str, places: Mapping[str, Place]) -> list[str]:
    whole = [code for code, item in places.items() if item.name.casefold() == text.casefold()]
    if whole:
        return whole
    if level == "metro":
        text = re.sub(r"(?i)\b(?:metro|micro|metropolitan|micropolitan|area)\b", " ", text).strip()
    place, states = text, set[str]()
    for cut in (",", " "):
        before, _, after = text.rpartition(cut)
        fips = [_STATE_FIPS.get(part.strip().casefold()) for part in after.split("-")]
        if before.strip() and all(fips):
            place, states = before, {code for code in fips if code}
            break
    wanted = _place_words(place)
    if not wanted:
        return []
    held = {
        code: _place_words(item.name.rpartition(",")[0])
        for code, item in places.items()
        if states <= item.states
    }
    if level == "county" and states == {"11"}:
        return list(held)  # Washington, DC is one county with another name.
    # LaSalle County can also be written La Salle County.
    joined = [code for code, words in held.items() if "".join(words) == "".join(wanted)]
    found = [code for code, words in held.items() if set(wanted) <= set(words)]
    # Lake County is not also Red Lake County. Metro areas keep every fit, because the short name
    # Portland can mean the one in Oregon or the one in Maine.
    exact = [code for code in found if set(held[code]) == set(wanted)] if level == "county" else []
    return exact or found or joined


class CensusBusinessAdapter(SourceAdapter):
    provider_id = PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {
            "industries.search",
            "establishments.count",
            "establishments.top_areas",
            "firms.by_size",
        }

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Census Business Counts",
            description=(
                "Size a market: how many businesses an industry has in a ZIP code, county, metro "
                "area, state or the US, and how many employees they have."
            ),
            homepage="https://www.census.gov/programs-surveys/cbp.html",
            license="U.S. Government work, public domain in the United States",
            attribution="U.S. Census Bureau",
            capabilities=(
                CapabilityDescriptor(
                    id="industries.search",
                    summary=(
                        "Find the NAICS industry code for a kind of business, such as dentists, "
                        "plumbers or software."
                    ),
                    input_model=IndustrySearch,
                ),
                CapabilityDescriptor(
                    id="establishments.count",
                    summary=(
                        "Count how many businesses of one industry are in a ZIP code, county, "
                        "metro area, state or the US, by number of employees."
                    ),
                    input_model=LocationCount,
                ),
                CapabilityDescriptor(
                    id="establishments.top_areas",
                    summary=(
                        "Rank the ZIP codes, counties, metro areas or states with the most "
                        "businesses in one industry, with an optional minimum employee count."
                    ),
                    input_model=TopAreas,
                ),
                CapabilityDescriptor(
                    id="firms.by_size",
                    summary=(
                        "Count how many companies in one industry have under 5, 20 to 99, 100 to "
                        "499 or 500 or more employees, in the US or one state."
                    ),
                    input_model=FirmSizes,
                ),
            ),
        )

    async def _file(self, url: str, ending: str = "") -> BulkFile:
        file = await read_file(
            self._http,
            self._settings,
            provider=self.provider_id,
            url=url + ending,
            allowed_hosts=HOSTS,
            max_bytes=_MAX_DOWNLOAD,
        )
        _check_end(file, url)
        return replace(file, source_url=url)

    async def _industries(self) -> dict[str, Industry]:
        async def build() -> dict[str, Industry]:
            return _read_industries(await self._file(_NAICS_URL))

        return await self._memory.remember(_NAICS_URL, build)

    async def _table(
        self, url: str, needed: tuple[str, ...], example: bytes, *, plain: bool = False
    ) -> Table:
        def parse(file: BulkFile) -> Table:
            return _open_table(_zip_text(file) if plain else file, needed, example)

        async def build() -> Table:
            try:
                file = await self._file(url)
            except UpstreamResponseTooLarge:
                file = await again()
            return await asyncio.to_thread(parse, file)

        async def again() -> BulkFile:
            try:
                return await self._file(url, _IN_PARTS)
            except UpstreamResponseTooLarge as exc:
                why = str(exc).rstrip(".")
                raise UpstreamError(
                    f"{PROVIDER} did not send {url} in parts. {why}. Try again in a minute"
                ) from exc

        return await self._memory.remember(url, build)

    async def _location_table(self, level: str) -> Table:
        needed = ("naics", "est", *_BAND_COLUMNS, *_LOCATION_COLUMNS[level])
        return await self._table(_LOCATION_URLS[level], needed, b',"------",')

    async def _industry(self, naics: str | None) -> tuple[Industry, str]:
        if naics is None:
            return _ALL_INDUSTRIES, ""
        industries = await self._industries()
        code = _SECTOR_OF.get(naics, naics)
        if code not in industries:
            raise InvalidOptions(
                f"NAICS {naics} is not in these files. They use 2017 codes, so a newer code can "
                f"differ. {_NOT_COVERED} Find a code with industries.search"
            )
        note = ""
        if code != naics:
            note = f" Code {naics} is part of sector {code}. The file has only the whole sector."
        return industries[code], note

    async def _places(self, level: str) -> dict[str, Place]:
        if level not in _PLACE_FILES:
            return {}
        url, read = _PLACE_FILES[level]

        async def build() -> dict[str, Place]:
            return read(await self._file(url))

        return await self._memory.remember(url, build)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "industries.search" and isinstance(options, IndustrySearch):
            return await self._find_industries(options)
        if capability_id == "establishments.count" and isinstance(options, LocationCount):
            return await self._count(options)
        if capability_id == "establishments.top_areas" and isinstance(options, TopAreas):
            return await self._top_areas(options)
        if capability_id == "firms.by_size" and isinstance(options, FirmSizes):
            return await self._firms(options)
        raise InvalidOptions(f"Unknown capability {capability_id}")

    async def _find_industries(self, options: IndustrySearch) -> AdapterResult:
        industries = await self._industries()
        found, extra = await asyncio.to_thread(_search, industries, options)
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        end = options.offset + options.limit
        for item, same in found[options.offset : end]:
            prefix = item.naics[:2]
            sector = industries.get(_SECTOR_OF.get(prefix, prefix))
            facts: dict[str, JsonValue] = {
                "naics": item.naics,
                "name": item.name,
                "digits": item.digits,
                "sector": sector.name if sector else None,
                "same_as": cast(JsonValue, same),
                "naics_version": 2017,
                "source_url": _NAICS_URL,
            }
            rows.append(facts)
            items.append(
                Entity(
                    id=f"{PROVIDER}:naics2017:{item.naics}",
                    provider=PROVIDER,
                    title=f"{item.name} (NAICS {item.naics})",
                    name=item.name,
                    entity_type="industry",
                    url=_NAICS_URL,
                    identifiers={"naics_code": item.naics},
                    attributes=facts,
                )
            )
        note = (
            "Pass naics to the other calls. A longer code is a narrower industry. same_as lists "
            "broader codes with the same businesses. These are 2017 codes, which the 2023 counts "
            "use. Newer codes can differ."
        )
        return self._result("industries", rows, items, len(found), options, note + extra, None)

    async def _count(self, options: LocationCount) -> AdapterResult:
        level, code = next(
            (
                (name, value)
                for name in ("zip", "county", "metro", "state")
                if (value := getattr(options, name))
            ),
            ("us", "US"),
        )
        places = await self._places(level)
        if places:
            code = _find_place(code, level, places)
        (industry, extra), table = await asyncio.gather(
            self._industry(options.naics), self._location_table(level)
        )
        found = await asyncio.to_thread(self._area_rows, table, level, industry, code)
        urls = [table.url]
        totals: dict[str, str] | None = None
        if level == "zip" and (not found or industry is _ALL_INDUSTRIES):
            zip_table = await self._table(
                _ZIP_TOTALS_URL, ("zip", "name", "emp_nf", "emp", "ap_nf", "ap", "est"), b'"'
            )
            totals = next(
                (r for r in zip_table.rows(f'"{code}",'.encode()) if r["zip"] == code), None
            )
            urls.append(zip_table.url)
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for _, row in found:
            facts = self._area_facts(level, code, row, places, industry)
            facts |= self._sizes(level, row, totals, industry)
            facts["source_url"] = table.url
            rows.append(facts)
            items.append(self._observation(level, code, facts, _locations(row), None))
        if found:
            note = _count_note(found[0][1])
            if level != "zip" or industry is _ALL_INDUSTRIES:
                note += " Jobs and payroll carry small changes that protect privacy."
        elif level == "zip" and totals is None:
            note = (
                f"ZIP code {code} is not in the 2023 file. It has fewer than 3 business locations "
                "of any kind, or it does not exist."
            )
        else:
            where = f"ZIP code {code}"
            if level != "zip":
                where = places[code].name if places else _STATES[code][1]
            note = (
                f"No row for {industry.name} in {where}. {_NOTE_SMALL} So there are 0, 1 or 2 "
                "locations. This is not proof of zero."
            )
        return self._result("counts", rows, items, len(rows), None, note + extra, table, urls)

    @staticmethod
    def _area_rows(
        table: Table, level: str, industry: Industry, code: str | None
    ) -> list[tuple[str, dict[str, str]]]:
        found = []
        for row in table.rows(f',"{industry.padded}",'.encode()):
            # Other lfo rows split the same locations by legal form.
            if row["naics"] != industry.padded or row.get("lfo", "-") != "-":
                continue
            if level == "us":
                area = "US"
            elif level == "state":
                area = _FIPS.get(row["fipstate"], (row["fipstate"], ""))[0]
            elif level == "county":
                area = row["fipstate"] + row["fipscty"]
            else:
                area = row["msa" if level == "metro" else "zip"]
            if code is None or area == code:
                found.append((area, row))
        return found

    @staticmethod
    def _area_facts(
        level: str, code: str, row: dict[str, str], places: dict[str, Place], industry: Industry
    ) -> dict[str, JsonValue]:
        facts: dict[str, JsonValue] = {"area_type": level, "area_code": code}
        if level == "us":
            facts["area_name"] = "United States"
        elif level == "state":
            facts["area_name"] = _STATES[code][1] if code in _STATES else None
        elif level == "zip":
            facts["area_name"] = row["name"].strip() or None
            facts["state"] = row["stabbr"].strip() or None
            facts["county"] = row["cty_name"].strip() or None
        else:
            facts["area_name"] = places[code].name if code in places else None
            if level == "county":
                facts["state"] = _FIPS.get(code[:2], (None, ""))[0]
        return facts | {
            "naics": industry.naics or None,
            "industry": industry.name,
            "year": _YEAR,
        }

    @staticmethod
    def _sizes(
        level: str, row: dict[str, str], totals: dict[str, str] | None, industry: Industry
    ) -> dict[str, JsonValue]:
        total = _locations(row)
        counts = _fill(total, _bands(row))
        bands: list[JsonValue] = []
        for (_, suffix, label), found in zip(_BANDS, counts, strict=True):
            band: dict[str, JsonValue] = {"employees": label, "locations": found}
            if found is None:
                band["missing_reason"] = "Fewer than 3 locations, so the count is withheld."
            if level in ("us", "state"):
                jobs = _published(row, f"e{suffix}", f"e{suffix}nf")
                pay = _published(row, f"a{suffix}", f"a{suffix}nf")
                if found == 0:
                    jobs = pay = 0
                band["total_employees"] = jobs
                band["annual_payroll_usd"] = _dollars(pay)
                if found is not None and (jobs is None or pay is None):
                    band["missing_reason"] = _WITHHELD
            bands.append(band)
        facts: dict[str, JsonValue] = {"locations": total}
        source = totals if level == "zip" else row
        if source is None or (level == "zip" and industry is not _ALL_INDUSTRIES):
            facts |= {
                "total_employees": None,
                "annual_payroll_usd": None,
                "missing_reason": _NO_ZIP_JOBS,
            }
        else:
            jobs = _published(source, "emp", "emp_nf")
            pay = _published(source, "ap", "ap_nf")
            facts |= {
                "total_employees": jobs,
                "employees_changed_by": _NOISE.get(source["emp_nf"]),
                "annual_payroll_usd": _dollars(pay),
                "payroll_changed_by": _NOISE.get(source["ap_nf"]),
            }
            if jobs is None or pay is None:
                facts["missing_reason"] = _WITHHELD
        facts["size_bands"] = bands
        facts["locations_in_withheld_bands"] = total - sum(count or 0 for count in counts)
        return facts

    @staticmethod
    def _observation(
        level: str, code: str, facts: dict[str, JsonValue], value: int, minimum: int | None
    ) -> Observation:
        naics = facts["naics"]
        identifiers = {} if level == "us" else {_AREA_IDS[level]: code}
        if naics:
            identifiers["naics_code"] = str(naics)
        size = f" with {minimum} or more employees" if minimum else ""
        least = "at least " if facts.get("is_minimum") else ""
        where = facts["area_name"] or code
        if level == "zip":
            where = f"{where} {code}"
        suffix = f":{minimum}+" if minimum else ""
        return Observation(
            id=f"{PROVIDER}:locations:{_YEAR}:{level}:{code}:{naics or 'all'}{suffix}",
            provider=PROVIDER,
            title=f"{facts['industry']}{size} in {where}: {least}{value:,} locations ({_YEAR})",
            metric="business locations",
            value=value,
            unit="locations",
            url=str(facts["source_url"]),
            identifiers=identifiers,
            dimensions={
                "area": facts["area_name"],
                "industry": facts["industry"],
                "year": _YEAR,
                "min_employees": minimum,
            },
            attributes=facts,
        )

    async def _top_areas(self, options: TopAreas) -> AdapterResult:
        level = options.area
        (industry, extra), table, places = await asyncio.gather(
            self._industry(options.naics), self._location_table(level), self._places(level)
        )
        found = await asyncio.to_thread(self._area_rows, table, level, industry, None)
        ranked, no_area, hidden = await asyncio.to_thread(_rank, found, options, places)
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        page = ranked[options.offset : options.offset + options.limit]
        for place, item in enumerate(page, options.offset + 1):
            code, row = item.code, item.row
            facts: dict[str, JsonValue] = {
                "rank": place,
                **self._area_facts(level, code, row, places, industry),
                "min_employees": options.min_employees,
                "locations": item.fewest,
                "is_minimum": item.most > item.fewest,
                "could_be_up_to": item.most,
                "locations_of_all_sizes": _locations(row),
            }
            if level != "zip":
                facts["total_employees"] = _published(row, "emp", "emp_nf")
                facts["annual_payroll_usd"] = _dollars(_published(row, "ap", "ap_nf"))
            facts["source_url"] = table.url
            rows.append(facts)
            items.append(self._observation(level, code, facts, item.fewest, options.min_employees))
        note = _areas_note(options, page, no_area, hidden)
        if not ranked:
            note = f"No area has a published count for this search. {note}"
        return self._result("areas", rows, items, len(ranked), options, note + extra, table)

    async def _firms(self, options: FirmSizes) -> AdapterResult:
        (industry, extra), table = await asyncio.gather(
            self._industry(options.naics),
            self._table(_FIRM_URLS[options.year], _FIRM_COLUMNS, b"00,--,", plain=True),
        )
        where = _STATES[options.state][1] if options.state else "United States"
        held = await asyncio.to_thread(_firm_rows, table, options.state, industry)
        rows: list[JsonValue] = []
        items: list[Primitive] = []
        for size in _FIRM_SIZES:
            if size in held:
                item = self._firm_size(held[size], size, options, industry, table)
                rows.append(item.attributes)
                items.append(item)
        published = {size: _firm_count(row) for size, row in held.items()}
        known = _fill_firms(published)
        separate = [size for size, (_, overlaps) in _FIRM_SIZES.items() if not overlaps]
        worked_out: list[JsonValue] = [
            {"company_employees": _FIRM_SIZES[size][0], "firms": known[size]}
            for size in separate
            if size not in held and known[size] is not None
        ]
        withheld: list[JsonValue] = [
            _FIRM_SIZES[size][0] for size in separate if rows and known[size] is None
        ]
        note = _NOTE_FIRMS
        if worked_out or withheld:
            note += f" {_NOTE_SMALL}"
        if worked_out:
            note += " worked_out_sizes has counts of 0, 1 or 2 that follow from the totals."
        if withheld:
            note += " Each of the withheld_sizes has 0, 1 or 2 firms."
        if not rows:
            note = (
                f"No row for {industry.name} in {where}. {_NOTE_SMALL} So there are 0, 1 or 2 "
                "firms. This is not proof of zero."
            )
        result = self._result("sizes", rows, items, len(rows), None, note + extra, table)
        every = published.get("Total")
        cast(dict[str, JsonValue], result.data).update(
            year=options.year,
            firms_of_all_sizes=every,
            worked_out_sizes=worked_out,
            withheld_sizes=withheld,
            firms_in_withheld_sizes=(
                None if every is None else every - sum(known[size] or 0 for size in separate)
            ),
        )
        return result

    @staticmethod
    def _firm_size(
        row: dict[str, str], size: str, options: FirmSizes, industry: Industry, table: Table
    ) -> Observation:
        label, overlaps = _FIRM_SIZES[size]
        where = _STATES[options.state][1] if options.state else "United States"
        firms = _firm_count(row)
        jobs = _published(row, "EMPL", "EMPLFL_N")
        pay = _published(row, "PAYR", "PAYRFL_N")
        facts: dict[str, JsonValue] = {
            "company_employees": label,
            "overlaps_other_rows": overlaps,
            "firms": firms,
            "locations": _number(row["ESTB"]),
            "total_employees": jobs,
            "employees_changed_by": _NOISE.get(row["EMPLFL_N"]),
            "annual_payroll_usd": _dollars(pay),
            "payroll_changed_by": _NOISE.get(row["PAYRFL_N"]),
            "area_code": options.state or "US",
            "area_name": where,
            "naics": industry.naics or None,
            "industry": industry.name,
            "year": options.year,
            "source_url": table.url,
        }
        if "RCPT" in table.columns:
            facts["annual_sales_usd"] = _dollars(_published(row, "RCPT", "RCPTFL_N"))
        if jobs is None or pay is None:
            facts["missing_reason"] = _WITHHELD
        identifiers = {"naics_code": industry.naics} if industry.naics else {}
        if options.state:
            identifiers["state"] = options.state
        key = size.replace("<", "under-").replace("+", "-plus").casefold()
        return Observation(
            id=(
                f"{PROVIDER}:firms:{options.year}:{options.state or 'US'}:"
                f"{industry.naics or 'all'}:{key}"
            ),
            provider=PROVIDER,
            title=(
                f"{industry.name} firms in {where}, company size {label}: {firms:,} "
                f"({options.year})"
            ),
            metric="firms",
            value=firms,
            unit="firms",
            url=table.url,
            identifiers=identifiers,
            dimensions={
                "area": where,
                "industry": industry.name,
                "company_employees": label,
                "year": options.year,
            },
            attributes=facts,
        )

    @staticmethod
    def _result(
        key: str,
        rows: list[JsonValue],
        items: list[Primitive],
        total: int,
        paging: IndustrySearch | TopAreas | None,
        note: str,
        table: Table | None,
        urls: list[str] | None = None,
    ) -> AdapterResult:
        end = (paging.offset if paging else 0) + len(rows)
        data: dict[str, JsonValue] = {key: rows, "count": len(rows), "total": total, "note": note}
        if table:
            data |= {"year": _YEAR, "file_date": table.file_date}
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=urls or [table.url if table else _NAICS_URL],
            page=Page(total=total, next_cursor=str(end) if rows and end < total else None),
            cache_ttl_seconds=_CACHE_SECONDS,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CensusBusinessAdapter(settings, http)]
