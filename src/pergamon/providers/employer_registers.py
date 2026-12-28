"""How many people an employer reports, from benefit plan filings and two state tables.

No free US register publishes the staff count of every private company. Three public files come
close, and each counts something else, so their numbers are never mixed.

The Labor Department posts every Form 5500 and every short Form 5500-SF of a plan year. Both give
the people still employed who are covered by a benefit plan. The short form is what small employers
file, so the two files together name more than 800,000 employers. The files have no search API and
are about 160 MB for one year. They are read once a day into a temporary table that keeps one row
for each employer.

Oregon lists every employer with workers' compensation cover and gives a size range. New York lists
the weekly payrolls of contractors on public works. That table has no headcount.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import sqlite3
import threading
import zipfile
import zlib
from collections import Counter, OrderedDict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from functools import lru_cache
from importlib import resources
from itertools import accumulate
from operator import itemgetter
from typing import Any, Literal, cast
from urllib.parse import urlencode

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.company_names import SAME_WORD
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.benefit_providers import (
    _COMPANY_WORDS,
    _OWN_CODES,
    _PLAN_TYPES,
    _SHORT_WORDS,
    _codes_of,
    _fold,
    _in_industry,
    _industry_names,
    _letters,
    _maybe_person,
    _newest_year,
    _not_due,
    _spelled,
    _state,
    _word,
)
from pergamon.providers.bulk_files import BulkFile, Memory, free_memory, read_file
from pergamon.providers.rental_managers import _given_names

PLANS_HOST = "www.askebsa.dol.gov"
OREGON_HOST = "data.oregon.gov"
NEW_YORK_HOST = "data.ny.gov"
OREGON_TABLE = "q9zj-c8r2"
NEW_YORK_TABLE = "w2zp-sf2x"
_HOSTS = (PLANS_HOST, OREGON_HOST, NEW_YORK_HOST)

_FIRST_YEAR = 2010
_YEARS_KEPT = 2
_MAX_FILE_BYTES = 250_000_000
_MAX_UNPACKED = 1_500_000_000
_MAX_NAMES = 5_000
_MAX_WEEKS = 50_000
_TIMEOUT_SECONDS = 60.0
# The phone of a very small firm is often the owner's own.
_SMALL = 10
# A first name counts as one when this many people sign with it.
_COMMON = 20

Facts = dict[str, JsonValue]
Row = dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Form:
    file: str
    name: str
    # The code for a plan of one employer. The forms number the kinds of plan differently.
    single: str
    # Codes for funds and pooled accounts, which are not plans of an employer.
    pooled: str
    columns: tuple[str, ...]
    signer: str


# The columns follow the order of _KEPT.
_KEPT = (
    "ein plan start finish active name dba city state zip phone naics pension welfare final filing "
    "received"
).split()
_FORMS = (
    _Form(
        "F_5500",
        "Form 5500",
        single="2",
        pooled="4",
        columns=(
            "SPONS_DFE_EIN",
            "SPONS_DFE_PN",
            "FORM_PLAN_YEAR_BEGIN_DATE",
            "FORM_TAX_PRD",
            "TOT_ACTIVE_PARTCP_CNT",
            "SPONSOR_DFE_NAME",
            "SPONS_DFE_DBA_NAME",
            "SPONS_DFE_MAIL_US_CITY",
            "SPONS_DFE_MAIL_US_STATE",
            "SPONS_DFE_MAIL_US_ZIP",
            "SPONS_DFE_PHONE_NUM",
            "BUSINESS_CODE",
            "TYPE_PENSION_BNFT_CODE",
            "TYPE_WELFARE_BNFT_CODE",
            "FINAL_FILING_IND",
            "ACK_ID",
            "DATE_RECEIVED",
            "TYPE_PLAN_ENTITY_CD",
        ),
        signer="ADMIN_SIGNED_NAME",
    ),
    _Form(
        "F_5500_SF",
        "Form 5500-SF",
        single="1",
        pooled="",
        columns=(
            "SF_SPONS_EIN",
            "SF_PLAN_NUM",
            "SF_PLAN_YEAR_BEGIN_DATE",
            "SF_TAX_PRD",
            "SF_TOT_ACT_PARTCP_EOY_CNT",
            "SF_SPONSOR_NAME",
            "SF_SPONSOR_DFE_DBA_NAME",
            "SF_SPONS_US_CITY",
            "SF_SPONS_US_STATE",
            "SF_SPONS_US_ZIP",
            "SF_SPONS_PHONE_NUM",
            "SF_BUSINESS_CODE",
            "SF_TYPE_PENSION_BNFT_CODE",
            "SF_TYPE_WELFARE_BNFT_CODE",
            "SF_FINAL_FILING_IND",
            "ACK_ID",
            "DATE_RECEIVED",
            "SF_PLAN_ENTITY_CD",
        ),
        signer="SF_ADMIN_SIGNED_NAME",
    ),
)
_DEGREES = (
    "M ?D|D ?D ?S|D ?M ?D|D ?O|D ?C|D ?V ?M|D ?P ?M|O ?D|C ?P ?A|ESQ|ATTY|PH ?D|L ?M ?F ?T"
    "|L ?C ?S ?W"
)
# Companies whose name is only a person's name.
_NAMED_FIRMS = re.compile(
    r"^(?:DAVID C COOK|ETHAN ALLEN|LEO A DALY|MADISON REED|QUINN JOHNSTON|ROBERT WALTERS"
    r"|SPENCER OGDEN)\b"
)
_DEGREE = re.compile(rf"[,\s]+(?:{_DEGREES})\W*$")
_TITLES = re.compile(rf"[,\s]+(?:{_DEGREES}|JR|SR|II|III|IV)\W*$")
# Some of these file the plan of their members as if it covered one employer.
_UNIONS = "813930"
_MEMBERS = re.compile(
    r"^(?!.*\b(?:COLLEGE|UNIVERSITY|MENTAL HEALTH)\b).*\b(?:TRUSTEES|BROTHERHOOD|VEBA|AFL ?CIO"
    r"|(?:LOCAL|LODGE) (?:UNION|NO|\d+)|VOLUNTARY EMPLOYEE|BENEVOLENT|FRATERNAL ORDER"
    r"|(?:INTERNATIONAL|LABOR|TRADES|WORKERS) UNION|(?:FIREFIGHTERS|POLICE|SHERIFF|TROOPERS)\b.*"
    r"\b(?:ASSN|ASSOC|ASSOCIATION|TRUST)"
    r"|(?:BENEFIT|EDUCATION|EMPLOYEES|ENFORCEMENT|HEALTH|OFFICERS|PATROLMENS|PILOTS|PROTECTIVE"
    r"|RELIEF|RESEARCH|TEACHERS) (?:ASSN|ASSOC|ASSOCIATION)"
    r"|(?:BENEFITS?|HEALTH|PENSION|TRUST|WELFARE) (?:FUND|TRUST))\b"
)
# Temporary staff, payroll firms and firms that lease staff to other companies.
_LEASING = ("5613", "541214")
_LEASES = re.compile(
    r"\b(?:PEO|PROFESSIONAL EMPLOYER|EMPLOYER (?:SERVICES|SOLUTIONS|FLEXIBLE)|STAFFING|PERSONNEL"
    r"|PAYROLL|INSPERITY|TRINET|PAYCHEX|JUSTWORKS|VENSURE|COADVANTAGE)\b"
)
_NOT_LETTERS = re.compile(r"[^A-Z0-9|]+")
_BANDS: dict[str, tuple[int, int | None]] = {
    "1-10": (1, 10),
    "11-49": (11, 49),
    "50-99": (50, 99),
    "100-499": (100, 499),
    "500 or more": (500, None),
}
_NO_BAND = "unavailable"
_OWNERS = {
    "10": "federal government",
    "20": "state government",
    "30": "local government",
    "50": "private",
}
# One person, a married couple and an estate.
_PEOPLE = ("1", "4", "D")
# General partnerships and trusts. Many are in the names of a couple.
_TRUSTS = "C"
_PARTNERS = ("5", _TRUSTS)
_NO_PLACE = "XX"
_MATCHES = ("same name", "starts with the name", "holds every word of the name")

_LICENSE = (
    "Benefit plan filings are U.S. Government Works, https://www.usa.gov/publicdomain/label/1.0/. "
    "Oregon and New York publish their tables as open data and name no license."
)
_PLANS_COUNT = "active participants in the employer's largest benefit plan"
_PLANS_NOTE = (
    "count is what the employer reported on its Form 5500 or 5500-SF. It counts people who still "
    "work there and are covered by the employer's largest plan, on the last day of that plan year. "
    "It covers all US sites together, so the city and state only place the company's address, and "
    "no single plant has a count. It is a floor and not the total staff. People who are not "
    "eligible, or who did not join a health plan, are not in it. One plan can also cover sister "
    "companies. Plans that several "
    "employers share are left out, which drops most union plans and staff leased from another "
    "firm. count_is says so when the filer looks like a union, fund or association, which can "
    "report its members, or like a staffing or payroll firm, which can report the staff of its "
    "clients. An employer without such a plan is not here, and that does not mean it "
    "has no staff. "
    "The city is the mailing address of the employer. To open a filing, search the EIN at "
    "https://www.efast2.dol.gov/5500Search/."
)
_PLACE_NOTE = (
    "Because count is a floor, a company with more people than max_people can be in this list, and "
    "one with enough people can be missing. Employers that left the number blank are left out."
)
_PRIVATE_NOTE = (
    "Street addresses are left out, and so are phones of employers with 10 people or fewer, as "
    "they are often the owner's own."
)
_OREGON_NOTE = (
    "Oregon publishes a size range and withholds the exact number. The range counts the employees "
    "that were reported for the employer. The state does not say when it was last counted or "
    "whether staff outside Oregon are in it. The table lists employers with active workers' "
    "compensation cover and is replaced each month, on the date in as_of. Clients of staff leasing "
    "firms are not listed. The city is one address of the employer and not always its head office. "
    "One company can have several rows, one for each legal entity."
)
_NEW_YORK_NOTE = (
    "This table has no headcount. It has one line for each worker, kind of work and project in a "
    "week, so one person can have several lines and payroll_lines is not a number of people. Hours "
    "are only those on New York public works, not all work of the contractor. The city is where "
    "the project is, as the contractor typed it. Some typed Various, a county or a "
    "misspelled city, and a city search misses those. The table gives no address, phone or worker "
    "name."
)


def _place(data: Any) -> Any:
    """Read Austin, TX as a city and a state."""
    if isinstance(data, dict) and isinstance(data.get("city"), str):
        city, comma, state = data["city"].rpartition(",")
        if comma and _state(state):
            if data.get("state") and _state(str(data["state"])) != _state(state):
                raise ValueError("city and state name two different states")
            return {**data, "city": city, "state": state}
    return data


def _place_in(data: Any, home: str, name: str) -> Any:
    """Read Portland, OR as Portland in a table that holds one state."""
    if isinstance(data, dict) and isinstance(data.get("city"), str):
        city, comma, state = data["city"].rpartition(",")
        if comma and (code := _state(state)):
            if code != home:
                raise ValueError(f"This table only covers {name}")
            return {**data, "city": city}
    return data


class _Search(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Company name in any spelling. Leave out to list employers by place or size.",
    )
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="City, such as Portland."
    )
    zip: str | None = Field(
        default=None, pattern=r"^\d{3,5}$", description="ZIP code, or its first 3 or 4 digits."
    )
    limit: int = Field(default=10, ge=1, le=200, description="How many employers to return.")
    offset: int = Field(default=0, ge=0, le=1_000_000, description="How many employers to skip.")

    @field_validator("company")
    @classmethod
    def _has_letters(cls, value: str | None) -> str | None:
        if value is not None and not _spelled(value):
            raise ValueError("Use at least one letter or number")
        return value


class _Sized(_Search):
    min_people: int | None = Field(
        default=None, ge=0, le=10_000_000, description="Fewest people, such as 50."
    )
    max_people: int | None = Field(
        default=None, ge=0, le=10_000_000, description="Most people, such as 200."
    )
    industry: str | None = Field(
        default=None,
        min_length=3,
        max_length=80,
        description="Kind of business in plain words, such as construction, trucking or hospitals.",
    )
    naics: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description="NAICS industry code or its first digits, such as 622 or 238.",
    )
    sort: Literal["largest", "smallest"] = Field(
        default="largest",
        description="Most or fewest people first. With a company, the closest name comes first.",
    )

    @model_validator(mode="after")
    def _sizes_in_order(self) -> _Sized:
        low, high = self.min_people, self.max_people
        if low is not None and high is not None and low > high:
            raise ValueError("min_people is larger than max_people")
        if self.industry and self.naics:
            raise ValueError("Give either industry or naics")
        return self


class PlanCounts(_Sized):
    ein: str | None = Field(
        default=None,
        pattern=r"^\d{2}-?\d{7}$",
        description="The employer's tax number, such as 12-3456789. Use it alone.",
    )
    state: str | None = Field(
        default=None, min_length=2, max_length=30, description="US state, such as Ohio or OH."
    )
    plan_year: int | None = Field(
        default=None,
        ge=_FIRST_YEAR,
        le=2100,
        description=(
            "Year in which the plan's 12 months start. Leave out for the newest year that most "
            "employers have filed for."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _city_with_state(cls, data: Any) -> Any:
        return _place(data)

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        code = _state(value) if value else None
        if value and not code:
            raise ValueError("Use a US state or territory such as Texas, TX or PR")
        return code

    @model_validator(mode="after")
    def _ein_or_name(self) -> PlanCounts:
        if self.ein and self.company:
            raise ValueError("Give either company or ein")
        return self


class OregonEmployers(_Sized):
    include_government: bool = Field(
        default=False,
        description="true to list public agencies too. A company search always looks at them.",
    )

    @model_validator(mode="before")
    @classmethod
    def _city_in_oregon(cls, data: Any) -> Any:
        return _place_in(data, "OR", "Oregon")


class NewYorkContractors(_Search):
    trade: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description="Kind of work on the payroll, such as Laborer, Electrician or Asbestos.",
    )
    week_from: date | None = Field(
        default=None,
        description="First week ending date to read. Leave out for the 28 days before week_to.",
    )
    week_to: date | None = Field(
        default=None, description="Last week ending date to read. Leave out for today."
    )

    @model_validator(mode="before")
    @classmethod
    def _city_in_new_york(cls, data: Any) -> Any:
        return _place_in(data, "NY", "New York")

    @model_validator(mode="after")
    def _short_span(self) -> NewYorkContractors:
        first, last = self.weeks
        if first > last:
            raise ValueError("week_from is after week_to")
        if last - first > timedelta(days=92):
            raise ValueError("Ask for 92 days or less")
        return self

    @property
    def weeks(self) -> tuple[date, date]:
        last = self.week_to or datetime.now(UTC).date()
        return self.week_from or last - timedelta(days=28), last


class _Signers:
    """First names of the people who sign the forms. They tell a person from a company."""

    def __init__(self) -> None:
        self.first: Counter[str] = Counter()

    def add(self, name: str) -> None:
        first, space, _ = name.partition(" ")
        if space:
            self.first[first.upper()] += 1

    def start(self, name: str) -> bool:
        """A quick look at the first name, which can follow a title or an initial."""
        words = name.upper().replace(".", " ").replace(",", " ").split(None, 2)[:2]
        if words and len(words[0]) < 3:
            words = words[1:]
        return any(len(word) > 1 and self.first[word] >= _COMMON for word in words[:1])


def _begins(asked: Sequence[str], held: Sequence[str]) -> bool:
    """Base Camp Foods begins with Basecamp. Shane R. Sample does not begin with Shaner."""
    whole = "".join(asked)
    for number, text in enumerate(accumulate(held)):
        if text == whole:
            glued = number and len(held[number]) == 1 and len(held[number - 1]) > 1
            return not glued or [*held[: number + 1]] == [*asked]
    return False


def _tier(asked: Sequence[str], name: str) -> int | None:
    """0 for the same name, 1 when a name starts so, 2 when it holds every word."""
    held, whole = _spelled(name), "".join(asked)
    if "".join(held) == whole:
        return 0
    if _begins(asked, held):
        return 1
    inside = any(_begins(asked, held[start:]) for start in range(1, len(held)))
    return 2 if inside or set(asked) <= set(held) else None


def _closest(asked: Sequence[str], *names: str) -> int | None:
    tiers = [tier for name in names if name and (tier := _tier(asked, name)) is not None]
    return min(tiers, default=None)


def _sure_words(asked: Sequence[str]) -> list[str]:
    """Words that every spelling of the name holds. Management can also be listed as Mgmt."""
    many = {_word(word) for word in SAME_WORD} | {*_SHORT_WORDS.values()}
    return [word for word in asked if word not in many] or [*asked]


@lru_cache(maxsize=1)
def _company_words() -> frozenset[str]:
    path = resources.files("pergamon.data").joinpath("employer_registers_company_words.json")
    return frozenset(json.loads(path.read_text(encoding="utf-8"))["words"].split())


def _is_person(name: str, signers: _Signers | None = None) -> bool:
    """A name such as Jane Q Sample, DDS. It is a person who employs, not a company."""
    degree = _DEGREE.search(name.upper().replace(".", "")) is not None
    if signers is not None and not (degree or signers.start(name)):
        return False
    plain = _letters(name).replace(".", "")
    while (short := _TITLES.sub("", plain)) != plain:
        plain = short
    # Two names make a firm, and so do three surnames with commas.
    if re.search(r"[&+]| AND |,.*,", plain):
        return False
    words = re.findall(r"[A-Z0-9]+", plain)
    if words[:1] == ["DR"]:
        words = words[1:]
    if not words:
        return False
    if words[0] in ("MT", "ST") or _NAMED_FIRMS.match(" ".join(words)):
        return False
    return _company_words().isdisjoint(words) and _maybe_person(" ".join(words))


def _are_people(row: Row) -> bool:
    """A partnership or trust in the names of its owners, such as Robin Sample & Lee Sample."""
    code, name = str(row.get("entity_code")), _letters(str(row["legal_business_name"]))
    if code in _PEOPLE:
        return True
    if code not in _PARTNERS:
        return False
    if re.search(r"\b(?:LIVING|MARITAL|REVOCABLE|IRREVOCABLE|FAMILY) TRUST\b", name):
        return True
    words = re.findall(r"[A-Z0-9]+", name)
    if code == _TRUSTS:
        return any(len(word) == 1 for word in words[1:-1]) and not {*words} & {"INC", "LLC"}
    # Robin Sample & Lee Sample share a last name.
    if re.fullmatch(r"\w+ (?:\w+ )*(\w+) (?:&|AND) \w+ (?:\w+ )*\1", name):
        return True
    held = {*words} - {"JR", "SR", "II", "III"}
    if not _company_words().isdisjoint(held) or not _COMPANY_WORDS.isdisjoint(held):
        return False
    return not _given_names().isdisjoint(held)


def _phone(text: str, count: int | None) -> str | None:
    if count is None or count <= _SMALL or not re.fullmatch(r"\d{10}", text):
        return None
    return f"{text[:3]}-{text[3:6]}-{text[6:]}"


def _kinds(codes: str) -> list[JsonValue]:
    pairs = re.findall(r"\d[A-Z]", codes)
    return [*dict.fromkeys(_PLAN_TYPES[code] for code in pairs if code in _PLAN_TYPES)]


def _file_url(year: int, form: _Form) -> str:
    return f"https://{PLANS_HOST}/FOIA%20Files/{year}/Latest/{form.file}_{year}_Latest.zip"


class _Year:
    """One plan year in a temporary table, with one row for each employer."""

    def __init__(self, year: int) -> None:
        self._lock = threading.Lock()
        self._year = year
        self.shared = 0
        self._signers = _Signers()
        # An empty name makes SQLite keep the table in memory and spill to a file it deletes.
        self._db = sqlite3.connect("", check_same_thread=False)
        self._db.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-65536;"
            "PRAGMA temp_store=MEMORY;"
            f"CREATE TABLE plans ({', '.join(_KEPT)}, letters, form);"
        )

    def add(self, number: int, file: BulkFile) -> None:
        """Read one of the two files. The small one is done before the large one is here."""
        marks = ", ".join("?" * (len(_KEPT) + 2))
        with self._lock:
            rows = self._rows(self._year, _FORMS[number], number, file)
            self._db.executemany(f"INSERT INTO plans VALUES ({marks})", rows)

    def finish(self) -> _Year:
        # SQLite takes the other columns from the row that holds the maximum. So this finds the
        # newest filing of each plan, then the largest plan of each employer.
        with self._lock:
            self._db.executescript(
                "CREATE TABLE best (at INTEGER PRIMARY KEY, people, plans);"
                "INSERT INTO best SELECT at, max(active), count(*) FROM (SELECT ein, rowid AS at, "
                "active, max(start || received) FROM plans GROUP BY ein, plan) GROUP BY ein;"
                "CREATE TABLE employers AS SELECT plans.*, best.people, best.plans, NULL AS person "
                "FROM plans CROSS JOIN best ON best.at = plans.rowid;"
                "DROP TABLE plans; DROP TABLE best; CREATE UNIQUE INDEX by_ein ON employers (ein);"
            )
        return self

    def _find_people(self, where: str, values: Sequence[Any]) -> None:
        """Mark the rows of a search that are people. All rows at once would take seconds."""
        rows = self._db.execute(
            f"SELECT rowid, name FROM employers WHERE {where} AND person IS NULL", values
        ).fetchall()
        kinds = [(_is_person(name, self._signers), row) for row, name in rows]
        self._db.executemany("UPDATE employers SET person = ? WHERE rowid = ?", kinds)
        self._db.commit()

    def _rows(self, year: int, form: _Form, number: int, file: BulkFile) -> Iterator[Sequence[Any]]:
        url, found = file.source_url, 0
        try:
            with zipfile.ZipFile(io.BytesIO(file.content)) as archive:
                member = next(name for name in archive.namelist() if name.lower().endswith(".csv"))
                if archive.getinfo(member).file_size > _MAX_UNPACKED:
                    raise UpstreamError(f"{url} is too large to unpack")
                with archive.open(member) as raw:
                    text = io.TextIOWrapper(raw, "utf-8-sig", errors="replace", newline="")
                    lines = csv.reader(text)
                    header = next(lines, [])
                    if missing := sorted({*form.columns, form.signer} - {*header}):
                        raise UpstreamError(f"{url} no longer has these columns: {missing}")
                    cells = itemgetter(*map(header.index, form.columns))
                    signer, width = header.index(form.signer), len(header)
                    oldest = f"{year - 1}-01-01"
                    for line in lines:
                        if len(line) != width:
                            raise UpstreamError(f"{url} has a row with missing columns")
                        found += 1
                        self._signers.add(line[signer])
                        *kept, entity = cells(line)
                        # Late filings for much older years sit in the same file.
                        if kept[2] <= oldest or entity in ("", form.pooled) or not kept[0]:
                            continue
                        if entity != form.single:
                            self.shared += 1
                            continue
                        yield self._row(kept, number, url)
        except (zipfile.BadZipFile, StopIteration, zlib.error, EOFError, csv.Error) as error:
            raise UpstreamError(f"{url} is not a ZIP file with a readable CSV") from error
        if not found:
            raise UpstreamError(f"{url} has no filings")

    @staticmethod
    def _row(kept: list[Any], number: int, url: str) -> Sequence[Any]:
        active, name, dba, city = kept[4:8]
        if active and not active.isdecimal():
            raise UpstreamError(f"{url} has a participant count that is not a number")
        kept[4:8] = int(active) if active else None, name.strip(), dba.strip(), _fold(city.strip())
        return (*kept, _NOT_LETTERS.sub("", _fold(f"{name}|{dba}")), number)

    def _codes(self, column: str, fits: Any) -> list[str]:
        rows = self._db.execute(f"SELECT DISTINCT {column} FROM employers").fetchall()
        return [value for (value,) in rows if fits(value)]

    def _where(self, options: PlanCounts, codes: tuple[str, ...]) -> tuple[str, list[Any]]:
        tests, values = ["1"], list[Any]()

        def among(column: str, held: Sequence[str]) -> None:
            tests.append(f"{column} IN ({', '.join('?' * len(held))})")
            values.extend(held)

        if options.ein:
            among("ein", [options.ein.replace("-", "")])
        if options.state:
            among("state", [options.state])
        if options.city:
            city = _spelled(options.city)
            among("city", self._codes("city", lambda value: _spelled(value) == city)[:900])
        if options.zip:
            tests.append("zip LIKE ?")
            values.append(f"{options.zip}%")
        if codes:
            among("naics", self._codes("naics", _in_industry(codes))[:900])
        # An employer whose plan ended reports 0 people. A list leaves it out.
        low = options.min_people
        if low is None and not (options.company or options.ein):
            low = 1
        for bound, sign in ((low, ">="), (options.max_people, "<=")):
            if bound is not None:
                tests.append(f"people {sign} ?")
                values.append(bound)
        if options.company:
            for word in _sure_words(_spelled(options.company)):
                tests.append("instr(letters, ?)")
                values.append(word)
        return " AND ".join(tests), values

    def search(
        self, options: PlanCounts, codes: tuple[str, ...]
    ) -> tuple[list[Row], int, int, list[str]]:
        """The rows to show, how many fit, how many people were left out and how names match."""
        with self._lock:
            where, values = self._where(options, codes)
            self._find_people(where, values)
            order = "people DESC" if options.sort == "largest" else "people IS NULL, people"
            page = slice(options.offset, options.offset + options.limit)
            if options.company:
                asked, ranked, people = _spelled(options.company), [], 0
                found = self._db.execute(
                    f"SELECT rowid, name, dba, person FROM employers WHERE {where} "
                    f"ORDER BY {order}, ein",
                    values,
                )
                for row, name, dba, person in found:
                    tier = _closest(asked, name, dba)
                    people += bool(person) and tier is not None
                    if tier is not None and not person:
                        ranked.append((tier, row))
                ranked.sort(key=itemgetter(0))
                shown, total = ranked[page], len(ranked)
                rows = [self._read("rowid = ?", [row])[0] for _, row in shown]
                return rows, total, people, [_MATCHES[tier] for tier, _ in shown]
            counts = dict(
                self._db.execute(
                    f"SELECT person, count(*) FROM employers WHERE {where} GROUP BY person", values
                ).fetchall()
            )
            rows = self._read(
                f"{where} AND NOT person ORDER BY {order}, ein LIMIT ? OFFSET ?",
                [*values, options.limit, options.offset],
            )
            return rows, counts.get(0, 0), counts.get(1, 0), []

    def _read(self, where: str, values: Sequence[Any]) -> list[Row]:
        found = self._db.execute(f"SELECT * FROM employers WHERE {where}", values)
        names = [column[0] for column in found.description]
        return [dict(zip(names, row, strict=True)) for row in found]


def _plan_facts(row: Row, year: int) -> Facts:
    count = cast("int | None", row["people"])
    form = _FORMS[row["form"]]
    facts: Facts = {
        "employer": row["name"],
        "doing_business_as": row["dba"] or None,
        "count": count,
        "counts": _PLANS_COUNT,
        "count_is": "floor",
        "as_of": row["finish"] or None,
        "city": row["city"] or None,
        "state": row["state"] or None,
        "zip": row["zip"][:5] or None,
        "phone": _phone(row["phone"], count),
        "ein": f"{row['ein'][:2]}-{row['ein'][2:]}",
        "naics_code": row["naics"] or None,
        "industry": _industry_names().get(row["naics"]),
        "plan_kinds": _kinds(row["pension"] + row["welfare"]),
        "plans_filed": row["plans"],
        "form": form.name,
        "filing_id": row["filing"],
        "filed_date": row["received"] or None,
        "record_url": _file_url(year, form),
    }
    if row["naics"] == _UNIONS or _MEMBERS.search(_letters(str(row["name"]))):
        facts["count_is"] = "may be members, not staff"
        facts["count_reason"] = "The filer looks like a union, fund or association."
    elif row["naics"].startswith(_LEASING) or _LEASES.search(_letters(str(row["name"]))):
        facts["count_is"] = "may include people who work for its clients"
        facts["count_reason"] = "The filer looks like a staffing, payroll or staff leasing firm."
    if count is None:
        facts["count_reason"] = "The employer left the number blank."
    elif row["final"] == "1":
        facts["count_reason"] = "This was the last filing of the plan, so people may have left it."
    return facts


@dataclass(slots=True)
class _Table:
    """One Socrata table for one call. It keeps the date of the table and the links it read."""

    host: str
    name: str
    http: HttpGateway
    token: str | None
    updated: str | None = None
    urls: list[str] = field(default_factory=list)

    async def query(self, soql: str, *holds: str) -> list[Row]:
        """Run one query. Every row must have a value in the columns in ``holds``."""
        result = await self.http.get(
            f"https://{self.host}/resource/{self.name}.json",
            params={"$query": soql},
            headers={"X-App-Token": self.token} if self.token else None,
            allowed_hosts=_HOSTS,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.host)
        rows = await asyncio.to_thread(result.json)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UpstreamError(f"{self.host} sent a reply that is not a list of rows")
        found = cast("list[Row]", rows)
        if any(not row.get(column) for row in found for column in holds):
            raise UpstreamError(f"{self.host} sent rows without {' or '.join(holds)}")
        try:
            changed = parsedate_to_datetime(result.header("last-modified") or "")
            self.updated = changed.date().isoformat()
        except ValueError:
            pass
        self.urls.append(result.url)
        return found


def _text(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _like(value: str) -> str:
    return _text("%" + re.sub(r"[%_\\]", " ", value) + "%")


def _whole(row: Row, column: str) -> int:
    try:
        return int(row[column])
    except (KeyError, TypeError, ValueError) as error:
        raise UpstreamError(f"The publisher sent a row without a number in {column}") from error


def _size_in_words(facts: Facts) -> str | None:
    """What the number counts, its limit and its date, for a reader who sees no other field."""
    low, high, what = facts.get("count_from"), facts.get("count_to"), facts.get("counts")
    day = f", as of {facts['as_of']}" if facts.get("as_of") else ""
    if isinstance(count := facts.get("count"), int):
        limit = "At least " if facts["count_is"] == "floor" else ""
        doubt = "" if limit else f" This count {facts['count_is']}."
        return f"{limit}{count:,} {what}{day}.{doubt}"
    if isinstance(low, int):
        size = f"{low:,} to {high:,}" if isinstance(high, int) else f"{low:,} or more"
        return f"{size} {what}{day}."
    return cast("str | None", facts.get("count_reason"))


def _hours(row: Row) -> float:
    try:
        return float(row.get("regular") or 0) + float(row.get("overtime") or 0)
    except (TypeError, ValueError) as error:
        raise UpstreamError("New York sent hours that are not a number") from error


def _oregon_facts(row: Row, updated: str | None, options: OregonEmployers) -> Facts:
    band = str(row["employees_range"])
    low, high = _BANDS.get(band, (None, None))
    here = row.get("ppb_state") != _NO_PLACE
    number = str(row["employer_num"])
    facts: Facts = {
        "employer": row["legal_business_name"],
        "doing_business_as": row.get("dba_name"),
        "count": None,
        "count_from": low,
        "count_to": high,
        "counts": "employees reported by the employer, as a size range",
        "count_is": "range",
        "as_of": updated,
        "city": row.get("ppb_city") if here else None,
        "state": row.get("ppb_state") if here else None,
        "zip": row.get("ppb_zip") if here else None,
        "phone": _phone(f"{row.get('phone_area', '')}{row.get('phone', '')}", low),
        "naics_code": row.get("naics"),
        "industry": row.get("naics_description"),
        "ownership": _OWNERS.get(str(row.get("ownership"))),
        "employer_number": number,
        "record_url": f"https://{OREGON_HOST}/resource/{OREGON_TABLE}.json?employer_num={number}",
    }
    if low is None:
        facts["count_reason"] = "Oregon lists the size of this employer as unavailable."
    elif options.min_people is not None or options.max_people is not None:
        inside = low >= (options.min_people or 0) and (
            options.max_people is None or (high is not None and high <= options.max_people)
        )
        facts["whole_range_fits"] = inside
    if not here:
        facts["place_reason"] = "The state lists no location in Oregon for this employer."
        facts["mailing_city"] = row.get("mail_city")
        facts["mailing_state"] = row.get("mail_state")
    return facts


def _oregon_city(city: str) -> str:
    """Oregon writes Saint Helens and Mount Angel in full, and Milton Freewater with no dash."""
    words = re.findall(r"[A-Z0-9]+", _fold(city).replace("'", ""))
    return "".join({"ST": "SAINT", "MT": "MOUNT"}.get(word, word) for word in words)


_OREGON_COLUMNS = (
    "employer_num, legal_business_name, dba_name, ownership, entity_code, naics, "
    "naics_description, employees_range, ppb_city, ppb_state, ppb_zip, phone_area, phone, "
    "mail_city, mail_state"
)


def _letters_of(names: str) -> str:
    """SoQL for a name in capitals without spaces and marks."""
    text = f"upper({names})"
    for mark in ("' '", "'-'", "'.'", "','", "''''"):
        text = f"replace({text}, {mark}, '')"
    return text


_OREGON_LETTERS = _letters_of("legal_business_name || ' ' || coalesce(dba_name, '')")


class EmployerRegistersAdapter(SourceAdapter):
    provider_id = "employer-registers"
    discovery_hosts = _HOSTS

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings, self._http = settings, http
        self._years: OrderedDict[int, Memory] = OrderedDict()
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US employer sizes from benefit plans and state registers",
            description=(
                "Minimum employee headcount of private US companies, counted from the benefit plan "
                "each files on Form 5500 or 5500-SF. Also employers by size range (OR only) and "
                "contractors on state public works (NY only). Needs no local import."
            ),
            homepage=f"https://{PLANS_HOST}/",
            license=_LICENSE,
            attribution=(
                "U.S. Department of Labor, Form 5500 datasets. Oregon Department of Consumer and "
                "Business Services. New York State Department of Labor."
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="headcounts.search",
                    summary=(
                        "How many employees does this private company have, at least? Which "
                        "companies in a city, state or industry have 50 to 200 staff? Counts "
                        "workers covered by the employer's benefit plan."
                    ),
                    input_model=PlanCounts,
                ),
                CapabilityDescriptor(
                    id="size_ranges.search",
                    summary=(
                        "Which employers have 11 to 49, 50 to 99, 100 to 499 or 500 or more "
                        "employees, by city and industry? Gives a size range, also for companies "
                        "without a benefit plan. State of OR only."
                    ),
                    input_model=OregonEmployers,
                ),
                CapabilityDescriptor(
                    id="public_works.search",
                    summary=(
                        "Which contractors have workers on public works in a city, by trade, with "
                        "weekly payroll lines, hours and projects? NY only. Not a headcount."
                    ),
                    input_model=NewYorkContractors,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if isinstance(options, PlanCounts):
            return await self._plans(options)
        if isinstance(options, OregonEmployers):
            return await self._oregon(options)
        return await self._new_york(cast(NewYorkContractors, options))

    # Benefit plans

    async def _year(self, year: int) -> _Year:
        memory = self._years.setdefault(year, Memory())
        self._years.move_to_end(year)
        while len(self._years) > _YEARS_KEPT:
            self._years.popitem(last=False)

        async def build() -> _Year:
            table = _Year(year)

            async def read(number: int, form: _Form) -> None:
                file = await read_file(
                    self._http,
                    self._settings,
                    provider="The Labor Department",
                    url=_file_url(year, form),
                    allowed_hosts=_HOSTS,
                    max_bytes=_MAX_FILE_BYTES,
                )
                await asyncio.to_thread(table.add, number, file)

            await asyncio.gather(*(read(*pair) for pair in enumerate(_FORMS)))
            return await asyncio.to_thread(table.finish)

        try:
            return cast(_Year, await memory.remember("employers", build))
        except UpstreamRejected as error:
            if error.upstream_status == 404:
                newest = _newest_year()
                # Only the publisher can be at fault for a year that is read without being asked.
                if year in (newest, newest - 1):
                    raise UpstreamError(
                        f"The Labor Department gave no files for plan year {year}, which should be "
                        "there. Try again later, or set plan_year to "
                        f"{newest if year < newest else year - 1}"
                    ) from error
                raise InvalidOptions(
                    f"The Labor Department has no files for plan year {year}. Try {_newest_year()}"
                ) from error
            raise
        finally:
            free_memory()

    async def _plans(self, options: PlanCounts) -> AdapterResult:
        codes = _industry(options)
        year = options.plan_year or _newest_year()
        table = await self._year(year)
        rows, total, people, matches = await asyncio.to_thread(table.search, options, codes)
        notes = []
        named = options.company or options.ein
        if named and not total and not people and options.plan_year is None:
            notes.append(
                f"No filing for {year}. A plan whose year starts late in {year} is not due yet, so "
                f"set plan_year to {year - 1} before you decide."
            )
        if year >= _newest_year():
            notes.append(_not_due(year))
        employers = [_plan_facts(row, year) for row in rows]
        for facts, match in zip(employers, matches, strict=False):
            facts["name_match"] = match
        if codes:
            wide = Counter[str]()
            for facts in employers:
                code = str(facts["naics_code"] or "")
                own = code.startswith((*codes, *_same_codes(codes)))
                facts["naics_match"] = "asked code" if own else "wider code"
                if not own:
                    wide[f"{code} {facts['industry'] or ''}".strip()] += 1
            if wide:
                groups = "; ".join(name for name, _ in wide.most_common(3))
                notes.append(
                    f"{wide.total()} of these {len(employers)} employers file a wider code "
                    f"({groups}), which the form uses for several trades. They have "
                    "naics_match=wider code. Check what each one does before you call it a match."
                )
        if not named and (options.min_people or options.max_people):
            notes.append(_PLACE_NOTE)
        return self._result(
            employers,
            total,
            options,
            [_file_url(year, form) for form in _FORMS],
            {"employers_named_like_a_person": people},
            [*notes, *_read_as(options, codes), _PLANS_NOTE, _PRIVATE_NOTE],
            "ein",
            {"plan_year": year, "plans_shared_by_several_employers": table.shared},
        )

    # Oregon

    async def _oregon(self, options: OregonEmployers) -> AdapterResult:
        codes = _industry(options)
        table = _Table(OREGON_HOST, OREGON_TABLE, self._http, self._settings.socrata_app_token)
        tests = ["true"]
        if options.city:
            tests.append(f"replace(upper(ppb_city), ' ', '') = {_text(_oregon_city(options.city))}")
        if options.zip:
            tests.append(f"starts_with(ppb_zip, {_text(options.zip)})")
        if codes:
            tests.append(
                "(" + " OR ".join(f"starts_with(naics, {_text(code)})" for code in codes) + ")"
            )
        low, high = options.min_people, options.max_people
        if low is not None or high is not None:
            bands = [
                _text(band)
                for band, (least, most) in _BANDS.items()
                if (most is None or most >= (low or 0)) and (high is None or least <= high)
            ]
            if not bands:
                raise InvalidOptions("max_people must be 1 or more")
            tests.append(f"employees_range in ({', '.join(bands)})")
        steps = ", ".join(
            f"employees_range = {_text(band)}, {n}" for n, band in enumerate(_BANDS, 1)
        )
        missing = 0 if options.sort == "largest" else 9
        way = "desc" if options.sort == "largest" else "asc"
        order = f"case({steps}, true, {missing}) {way}, legal_business_name, employer_num"
        notes: list[str] = []
        holds = ("employer_num", "legal_business_name", "employees_range")
        total: int | None
        if options.company:
            asked = _spelled(options.company)
            tests += [f"{_OREGON_LETTERS} like {_like(word)}" for word in _sure_words(asked)]
            found = await table.query(
                f"select {_OREGON_COLUMNS} where {' AND '.join(tests)} order by {order} "
                f"limit {_MAX_NAMES}",
                *holds,
            )
            ranked = []
            people = 0
            for row in found:
                names = str(row["legal_business_name"]), str(row.get("dba_name") or "")
                tier = _closest(asked, *names)
                if tier is None:
                    continue
                if _are_people(row):
                    people += 1
                else:
                    ranked.append((tier, row))
            ranked.sort(key=itemgetter(0))
            shown = ranked[options.offset : options.offset + options.limit]
            rows, matches = [row for _, row in shown], [_MATCHES[tier] for tier, _ in shown]
            total, left = len(ranked), {"people_who_employ_in_their_own_name": people}
            if len(found) >= _MAX_NAMES:
                total = None
                notes.append(
                    f"total is null, as only the first {_MAX_NAMES:,} similar names were read. Add "
                    "a city or more words."
                )
        else:
            matches = []
            groups = await table.query(
                f"select ownership, entity_code, count(*) as n where {' AND '.join(tests)} "
                "group by ownership, entity_code limit 1000",
                "n",
            )
            left = {"people_who_employ_in_their_own_name": 0, "government_employers": 0}
            total = 0
            for group in groups:
                public = str(group.get("ownership")) != "50" and not options.include_government
                if group.get("entity_code") in _PEOPLE:
                    left["people_who_employ_in_their_own_name"] += _whole(group, "n")
                elif public:
                    left["government_employers"] += _whole(group, "n")
                else:
                    total += _whole(group, "n")
            if options.include_government:
                del left["government_employers"]
            else:
                tests.append("ownership = 50")
            tests.append(f"entity_code not in ({', '.join(map(_text, _PEOPLE))})")
            owners = await table.query(
                "select employer_num, legal_business_name, entity_code where "
                f"{' AND '.join(tests)} and entity_code in ({', '.join(map(_text, _PARTNERS))}) "
                f"limit {_MAX_NAMES}",
                "employer_num",
                "legal_business_name",
            )
            if couples := [str(row["employer_num"]) for row in owners if _are_people(row)]:
                left["people_who_employ_in_their_own_name"] += len(couples)
                total -= len(couples)
                tests.append(f"employer_num not in ({', '.join(map(_text, couples))})")
            rows = await table.query(
                f"select {_OREGON_COLUMNS} where {' AND '.join(tests)} order by {order} "
                f"limit {options.limit} offset {options.offset}",
                *holds,
            )
            if not rows and options.offset < total:
                raise UpstreamError("Oregon counted employers and then sent none")
        if options.city and not total:
            place = f"replace(upper(ppb_city), ' ', '') = {_text(_oregon_city(options.city))}"
            known = await table.query(f"select count(*) as n where {place}", "n")
            if not known:
                raise UpstreamError("Oregon sent no count for the city")
            if not _whole(known[0], "n"):
                notes.append(f"The table has no employer in a city spelled {options.city}.")
        if strange := {str(row["employees_range"]) for row in rows} - {*_BANDS, _NO_BAND}:
            raise UpstreamError(f"Oregon has new size ranges: {sorted(strange)}")
        employers = [_oregon_facts(row, table.updated, options) for row in rows]
        for facts, match in zip(employers, matches, strict=False):
            facts["name_match"] = match
        if low is not None or high is not None:
            notes.append(
                "whole_range_fits is false when the range of an employer is only partly inside the "
                "sizes you asked for."
            )
        return self._result(
            employers,
            total,
            options,
            table.urls,
            left,
            [*notes, *_read_as(options, codes), _OREGON_NOTE, _PRIVATE_NOTE],
            "employer_number",
            {"updated": table.updated},
        )

    # New York

    async def _new_york(self, options: NewYorkContractors) -> AdapterResult:
        first, last = options.weeks
        table = _Table(NEW_YORK_HOST, NEW_YORK_TABLE, self._http, self._settings.socrata_app_token)
        where = f"week_ending_date between '{first}' and '{last}' and wages is not null"
        if options.city:
            place = _fold(options.city)
            # Some contractors type Albany, NY in the city column.
            where += (
                f" and (upper(project_city) = {_text(place)}"
                f" or starts_with(upper(project_city), {_text(place + ',')})"
                f" or starts_with(upper(project_city), {_text(place + ' NY ')}))"
            )
        if options.zip:
            where += f" and starts_with(project_zipcode, {_text(options.zip)})"
        if options.trade:
            where += f" and upper(work_category) like {_like(_fold(options.trade))}"
        asked = _spelled(options.company) if options.company else []
        for word in _sure_words(asked) if asked else ():
            where += f" and {_letters_of('account')} like {_like(word)}"
        weeks = await table.query(
            "select account, week_ending_date, count(*) as lines, sum(st_total_hours) as regular, "
            f"sum(ot_total_hours) as overtime, count(distinct prc_number) as projects where {where}"
            f" group by account, week_ending_date order by account limit {_MAX_WEEKS}",
            "week_ending_date",
            "lines",
        )
        if len(weeks) >= _MAX_WEEKS:
            raise InvalidOptions("That is too many payrolls. Ask for fewer weeks or one city")
        held: dict[str, list[Row]] = {}
        for week in weeks:
            held.setdefault(str(week.get("account") or ""), []).append(week)
        unnamed = len(held.pop("", []))
        ranked, people = [], 0
        for name, rows in held.items():
            tier = _closest(asked, name) if asked else 0
            if tier is None:
                continue
            if _is_person(name):
                people += 1
            else:
                ranked.append((tier, -sum(map(_hours, rows)), name))
        ranked.sort()
        shown = ranked[options.offset : options.offset + options.limit]
        cities = await self._cities(table, where, [name for *_, name in shown]) if shown else {}
        employers = []
        for tier, _, name in shown:
            busiest = max(held[name], key=lambda row: (_whole(row, "lines"), _hours(row)))
            query = f"select * where {where} and account = {_text(name)} limit 1000"
            facts: Facts = {
                "employer": name,
                "count": None,
                "counts": "payroll lines on New York public works, not people",
                "count_reason": "New York publishes payroll lines and no number of workers.",
                "payroll_lines": sum(_whole(row, "lines") for row in held[name]),
                "hours": round(sum(map(_hours, held[name])), 2),
                "weeks_with_payroll": len(held[name]),
                "busiest_week": {
                    "week_ending": str(busiest["week_ending_date"])[:10],
                    "payroll_lines": _whole(busiest, "lines"),
                    "hours": round(_hours(busiest), 2),
                    "projects": _whole(busiest, "projects"),
                },
                "as_of": max(str(row["week_ending_date"])[:10] for row in held[name]),
                "city": None,
                "state": None,
                "project_cities": [*cities.get(name, [])],
                "project_state": "NY",
                "record_url": f"https://{NEW_YORK_HOST}/resource/{NEW_YORK_TABLE}.json?"
                + urlencode({"$query": query}),
            }
            if asked:
                facts["name_match"] = _MATCHES[tier]
            employers.append(facts)
        notes = [
            f"This covers weeks that end from {first} to {last}. Weeks without work are left out."
        ]
        if not weeks:
            span = await table.query(
                "select min(week_ending_date) as first, max(week_ending_date) as last",
                "first",
                "last",
            )
            if not span:
                raise UpstreamError("New York sent no dates for its table")
            start, end = (str(span[0][key])[:10] for key in ("first", "last"))
            notes.append(f"The whole table holds weeks that end from {start} to {end}.")
        return self._result(
            employers,
            len(ranked),
            options,
            table.urls,
            {"contractors_named_like_a_person": people, "weekly_totals_without_a_name": unnamed},
            [*notes, _NEW_YORK_NOTE],
            "employer",
            {"updated": table.updated},
        )

    @staticmethod
    async def _cities(table: _Table, where: str, names: Iterable[str]) -> dict[str, list[str]]:
        """Up to five project cities of each contractor, the ones with the most lines first."""
        rows = await table.query(
            "select account, upper(project_city) as place, count(*) as lines where "
            f"{where} and account in ({', '.join(map(_text, names))}) "
            f"group by account, place order by lines desc limit {_MAX_WEEKS}",
            "account",
        )
        cities: dict[str, list[str]] = {}
        for row in rows:
            held = cities.setdefault(str(row["account"]), [])
            if row.get("place") and len(held) < 5:
                held.append(str(row["place"]))
        return cities

    def _result(
        self,
        employers: list[Facts],
        total: int | None,
        options: _Search,
        urls: list[str],
        left_out: dict[str, int],
        notes: Iterable[str],
        key: str,
        more: Facts,
    ) -> AdapterResult:
        end = options.offset + len(employers)
        further = bool(employers) and (total is None or end < total)
        notes = [*notes]
        if options.company and employers:
            notes.insert(
                0,
                "Names are candidates. Confirm one with another fact, such as the city.",
            )
        if options.company and (people := next(iter(left_out.values()), 0)):
            notes.append(
                f"{people:,} more names that match read like a private person and are left out."
            )
        if not employers and total:
            notes.insert(0, f"offset is past the last of {total:,} employers.")
        items: list[Primitive] = [
            Organization(
                id=f"{self.provider_id}:{facts[key]}",
                provider=self.provider_id,
                title=str(facts["employer"]),
                name=str(facts["employer"]),
                summary=_size_in_words(facts),
                industry=cast("str | None", facts.get("industry")),
                location=", ".join(str(facts[k]) for k in ("city", "state") if facts.get(k))
                or None,
                url=str(facts["record_url"]),
                identifiers={} if key == "employer" else {key: str(facts[key])},
                attributes=facts,
            )
            for facts in employers
        ]
        return AdapterResult(
            data={
                "employers": [*employers],
                "returned": len(employers),
                "total": total,
                "left_out": {**left_out},
                **more,
                "note": " ".join(notes),
            },
            primitives=items,
            source_urls=urls,
            page=Page(total=total, next_cursor=str(end) if further else None),
        )


def _industry(options: _Sized) -> tuple[str, ...]:
    if options.naics:
        return (options.naics,)
    if not options.industry:
        return ()
    if codes := _codes_of(options.industry):
        if isinstance(options, PlanCounts):
            # The form has a shorter list of codes. A plumbing part maker is only in its wide group
            # of metal products there, and that group would bring in every other metal shop.
            listed = tuple(c for c in codes if any(own.startswith(c) for own in _industry_names()))
            if codes[0] in listed:
                return listed
            # The codes come best first. Without the best one, a shop that sells cabinets would
            # stand in for the makers of cabinets, so the wide group of the best code is used.
            return tuple(c for c in codes if c[:3] == codes[0][:3])
        return codes
    raise InvalidOptions(
        f"{options.industry} is not a known kind of business. Set naics to a code instead"
    )


def _same_codes(codes: tuple[str, ...]) -> tuple[str, ...]:
    """The form's own number for an industry that NAICS numbers otherwise."""
    return tuple(own for start, own in _OWN_CODES.items() if any(c[:5] == start for c in codes))


def _read_as(options: _Sized, codes: tuple[str, ...]) -> list[str]:
    if not options.industry:
        return []
    return [f"{options.industry} was read as NAICS {', '.join(codes[:15])}."]


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [EmployerRegistersAdapter(settings, http)]
