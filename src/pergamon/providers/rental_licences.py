"""Real estate firm licences of eight states, where that licence covers managing rentals.

Most states have no licence called property manager. A firm that lets or manages homes for other
owners needs a real estate broker's licence, and the state publishes who holds one.

The lists also hold firms that only sell homes, so a licence never shows that a firm manages any.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Literal, NamedTuple

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.providers import florida_lodging

State = Literal["CO", "CT", "DE", "FL", "IL", "NY", "TX", "VA"]
_TIMEOUT_SECONDS = 90.0
_MOST_ROWS = 5_000
_VIRGINIA = "www.dpor.virginia.gov"
_VIRGINIA_LISTS = (
    f"https://{_VIRGINIA}/sites/default/files/Records%20and%20Documents/Regulant%20List"
)
_VIRGINIA_FILES = {
    "0226f__crnt.txt": "Real estate firm",
    "0226l__crnt.txt": "Real estate business entity",
}
_VIRGINIA_COLUMNS = (
    "BOARD",
    "OCCUPATION",
    "CERTIFICATE #",
    "INDIVIDUAL NAME",
    "BUSINESS NAME",
    "CITY",
    "STATE",
    "FIVE DIGIT ZIP CODE",
    "EXPIRATION DATE",
    "CERTIFICATION DATE",
    "LICENSE RANK",
)
_FLORIDA_FILE = (
    f"https://{florida_lodging.HOST}/sto/file_download/extracts/RealEstateCorpLicense.csv"
)


class LicenceSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: State = Field(
        description=(
            "State that gives the licence, not the state of the office. Other states have no list "
            "that this source reads."
        )
    )
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=150,
        description="Firm name or words of it, such as Example Property Management.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City of the firm's licensed address. Texas publishes a county only.",
    )
    limit: int = Field(default=20, ge=1, le=200, description="How many licences to return.")
    offset: int = Field(default=0, ge=0, le=5_000, description="How many licences to skip.")

    @field_validator("state", mode="before")
    @classmethod
    def _code(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        text = value.strip()
        return US_STATES.get(text.casefold(), text.upper())

    @field_validator("name")
    @classmethod
    def _has_words(cls, value: str | None) -> str | None:
        if value is not None and not _terms(value):
            raise ValueError("Use the name of a firm")
        return value

    @model_validator(mode="after")
    def _enough(self) -> LicenceSearch:
        if not self.name and not self.city:
            raise ValueError("Use the name of a firm, or a city to list its firms")
        if self.city and self.state == "TX":
            raise ValueError("Texas publishes no city. Use name for Texas")
        return self


class Licence(NamedTuple):
    name: str
    also: str
    kind: str
    number: str
    status: str
    expires: str | None
    issued: str | None
    city: str
    state: str
    zip: str
    record_url: str
    county: str = ""


@dataclass(frozen=True, slots=True)
class Register:
    publisher: str
    page: str
    law: str
    licence: str
    host: str
    table: str = ""
    # Our name to the publisher's column, and the rows that are firms.
    columns: tuple[tuple[str, str], ...] = ()
    where: str = ""


_BROKER = "a real estate broker's licence, which covers renting for others and not only selling"
REGISTERS: dict[str, Register] = {
    "VA": Register(
        "Virginia Department of Professional and Occupational Regulation",
        f"https://{_VIRGINIA}/RegulantLists",
        "Code of Virginia 54.1-2100",
        "a real estate firm licence. It covers renting property for others",
        _VIRGINIA,
    ),
    "FL": Register(
        florida_lodging.PUBLISHER,
        "https://www2.myfloridalicense.com/real-estate-commission/public-records/",
        "Florida Statutes 475.01",
        "a real estate corporation registration. It covers renting property for others",
        florida_lodging.HOST,
    ),
    "CO": Register(
        "Colorado Division of Real Estate",
        "https://data.colorado.gov/d/4zse-6bnw",
        "Colorado Revised Statutes 12-10-201",
        _BROKER,
        "data.colorado.gov",
        "4zse-6bnw",
        (
            ("name", "entityname"),
            ("kind", "licensetype"),
            ("number", "licensenumber"),
            ("status", "licensestatus"),
            ("expires", "licenseexpirationdate"),
            ("issued", "licensefirstissuedate"),
            ("city", "city"),
            ("state", "state"),
            ("zip", "zipcode"),
            ("record_url", "verifylicense"),
        ),
        "licensetype like 'Real Estate Company%'",
    ),
    "NY": Register(
        "New York Department of State",
        "https://data.ny.gov/d/yg7h-zjbf",
        "New York Real Property Law 440",
        _BROKER,
        "data.ny.gov",
        "yg7h-zjbf",
        (
            ("name", "business_name"),
            ("kind", "license_type"),
            ("number", "license_number"),
            ("expires", "license_expiration_date"),
            ("city", "business_city"),
            ("state", "business_state"),
            ("zip", "business_zip"),
        ),
        "license_type in ('CORPORATE BROKER', 'LIMITED LIABILITY BROKER', 'PARTNERSHIP BROKER', "
        "'TRADENAME BROKER', 'REAL ESTATE PRINCIPAL OFFICE')",
    ),
    "TX": Register(
        "Texas Real Estate Commission",
        "https://data.texas.gov/d/s7ft-44qi",
        "Texas Occupations Code 1101.002",
        _BROKER,
        "data.texas.gov",
        "s7ft-44qi",
        (
            ("name", "full_name"),
            ("kind", "license_type"),
            ("number", "license_number"),
            ("status", "status"),
            ("expires", "license_expiration_date"),
            ("issued", "original_license_date"),
            ("county", "county"),
        ),
        "license_type = 'Broker Company'",
    ),
    "IL": Register(
        "Illinois Department of Financial and Professional Regulation",
        "https://illinois-edp.data.socrata.com/d/pzzh-kp68",
        "225 ILCS 454/1-10",
        _BROKER,
        "illinois-edp.data.socrata.com",
        "pzzh-kp68",
        (
            ("name", "business_name"),
            ("also", "businessdba"),
            ("kind", "description"),
            ("number", "license_number"),
            ("status", "license_status"),
            ("expires", "expiration_date"),
            ("issued", "original_issue_date"),
            ("city", "city"),
            ("state", "state"),
            ("zip", "zip"),
        ),
        "license_type = 'REAL ESTATE' and business = 'Y' "
        "and description not like '%SCHOOL%' and description not like '%EDUCATION%'",
    ),
    "DE": Register(
        "Delaware Division of Professional Regulation",
        "https://data.delaware.gov/d/pjnv-eaih",
        "Delaware Code title 24, chapter 29",
        "a real estate main office permit. It covers renting property for others",
        "data.delaware.gov",
        "pjnv-eaih",
        (
            ("name", "combined_name"),
            ("kind", "license_type"),
            ("number", "license_no"),
            ("status", "license_status"),
            ("expires", "expiration_date"),
            ("issued", "issue_date"),
            ("city", "city"),
            ("state", "state"),
            ("zip", "zip_code"),
        ),
        "profession_id = 'Real Estate' and license_type = 'Main Office Permit'",
    ),
    "CT": Register(
        "Connecticut Department of Consumer Protection",
        "https://data.ct.gov/d/ngch-56tr",
        "Connecticut General Statutes 20-311",
        _BROKER,
        "data.ct.gov",
        "ngch-56tr",
        (
            ("name", "name"),
            ("also", "dba"),
            ("kind", "credential"),
            ("number", "fullcredentialcode"),
            ("status", "status"),
            ("expires", "expirationdate"),
            ("issued", "issuedate"),
            ("city", "city"),
            ("state", "state"),
            ("zip", "zip"),
        ),
        "credentialtype = 'REB' and type != 'INDIVIDUAL'",
    ),
}
HOSTS = tuple(dict.fromkeys(register.host for register in REGISTERS.values()))


@dataclass(frozen=True, slots=True)
class Found:
    licences: tuple[Licence, ...]
    updated: str | None
    urls: tuple[str, ...]


def _terms(text: str) -> list[str]:
    """The words of a name to look for. Marks and one-letter words are left to the match."""
    words = re.findall(r"[A-Z0-9]+", text.upper().replace("'", " "))
    ending = {"LLC", "INC", "CORP", "CO", "LTD", "LP", "LLP", "THE", "AND", "COMPANY"}
    return [word for word in words if len(word) > 1 and word not in ending] or words


def _day(text: str) -> str | None:
    for form in ("%m/%d/%Y", "%Y-%m-%dT%H:%M:%S.%f", "%d-%b-%y"):
        try:
            return datetime.strptime(text.strip(), form).date().isoformat()
        except ValueError:
            continue
    return None


def _stamp(result: HttpResult) -> str | None:
    text = result.header("x-soda2-truth-last-modified") or result.header("last-modified")
    try:
        return parsedate_to_datetime(text).date().isoformat() if text else None
    except ValueError:
        return None


def _foreign(result: HttpResult) -> UpstreamError:
    return UpstreamError(
        "The publisher did not send the expected licence list", upstream_status=result.status_code
    )


def _fits(row: Licence, asked: LicenceSearch) -> bool:
    held = f"{row.name} {row.also}".upper().replace("'", " ")
    city = asked.city.casefold() if asked.city else None
    return (city is None or row.city.casefold() == city) and all(
        re.search(rf"(?<![A-Z0-9]){re.escape(term)}", held) for term in _terms(asked.name or "")
    )


def is_current(licence: Licence, today: str) -> bool:
    lapsed = re.search(
        r"(?i)laps|expired|inactive|closed|suspend|revok|void|not renew|cancel|withdraw|surrender"
        r"|delinquent|denied|terminated|retired|deceased|relinquish",
        licence.status,
    )
    return not lapsed and (licence.expires is None or licence.expires >= today)


Ask = Callable[..., Awaitable[HttpResult]]


async def _table(asked: LicenceSearch, register: Register, ask: Ask) -> Found:
    columns = dict(register.columns)
    where = [register.where, f"{columns['name']} is not null"]
    for term in _terms(asked.name or ""):
        names = [f"upper({columns[c]}) like '%{term}%'" for c in ("name", "also") if c in columns]
        where.append(f"({' or '.join(names)})")
    if asked.city:
        city = asked.city.upper().replace("'", "''")
        where.append(f"upper({columns['city']}) = '{city}'")
    chosen = ", ".join(f"{column} as our_{ours}" for ours, column in columns.items())
    query = (
        f"select {chosen} where {' and '.join(where)} "
        f"order by {columns['name']}, {columns['number']} limit {_MOST_ROWS + 1}"
    )
    url = f"https://{register.host}/resource/{register.table}.csv"
    result = await ask(url, params={"$query": query})
    rows = list(csv.reader(io.StringIO(result.text.removeprefix("\ufeff"), newline="")))
    if not rows or rows[0] != [f"our_{ours}" for ours in columns]:
        raise _foreign(result)
    if len(rows) > _MOST_ROWS + 1:
        raise InvalidOptions(f"More than {_MOST_ROWS:,} licences fit. Add a name or a city")
    licences = []
    for row in rows[1:]:
        if len(row) != len(columns):
            raise _foreign(result)
        held = {ours: " ".join(value.split()) for ours, value in zip(columns, row, strict=True)}
        licences.append(
            Licence(
                name=held["name"],
                also=held.get("also", ""),
                kind=held["kind"].capitalize() if held["kind"].isupper() else held["kind"],
                number=held["number"],
                # New York lists current licences only and gives no status.
                status=held.get("status", "").title() or "listed as current",
                expires=_day(held.get("expires", "")),
                issued=_day(held.get("issued", "")),
                city=held.get("city", "").title(),
                state=held.get("state", ""),
                zip=held.get("zip", "")[:5],
                record_url=held.get("record_url", "") or register.page,
                county=held.get("county", ""),
            )
        )
    # The portal looks inside words, and Rent is not in Trent.
    fits = tuple(row for row in licences if _fits(row, asked))
    return Found(fits, _stamp(result), (result.url,))


def _virginia_rows(result: HttpResult, kind: str) -> Iterable[Licence]:
    lines = csv.reader(
        io.StringIO(result.content.decode("latin-1"), newline=""),
        delimiter="\t",
        quoting=csv.QUOTE_NONE,
    )
    header = [name.strip() for name in next(lines, [])]
    if not set(_VIRGINIA_COLUMNS) <= set(header):
        raise _foreign(result)
    seen = 0
    for line in lines:
        if not "".join(line).strip():
            continue
        row = {name: value.strip() for name, value in zip(header, line, strict=False)}
        if len(line) < len(header) - 1 or not re.fullmatch(r"\d{4,}", row["CERTIFICATE #"]):
            raise _foreign(result)
        seen += 1
        yield Licence(
            name=row["BUSINESS NAME"] or row["INDIVIDUAL NAME"],
            also="",
            kind=kind,
            number=row["CERTIFICATE #"],
            status="listed as current",
            expires=_day(row["EXPIRATION DATE"]),
            issued=_day(row["CERTIFICATION DATE"]),
            city=row["CITY"].title(),
            state=row["STATE"],
            zip=row["FIVE DIGIT ZIP CODE"],
            record_url=result.url,
        )
    if not seen:
        raise _foreign(result)


async def _virginia(asked: LicenceSearch, ask: Ask) -> Found:
    licences: list[Licence] = []
    dates, urls = [], []
    for name, kind in _VIRGINIA_FILES.items():
        result = await ask(f"{_VIRGINIA_LISTS}/{name}")

        def read(result: HttpResult = result, kind: str = kind) -> list[Licence]:
            return [row for row in _virginia_rows(result, kind) if _fits(row, asked)]

        licences += await asyncio.to_thread(read)
        dates.append(_stamp(result))
        urls.append(result.url)
    return Found(tuple(licences), min((d for d in dates if d), default=None), tuple(urls))


def _florida_rows(result: HttpResult) -> Iterable[Licence]:
    rows = csv.reader(io.StringIO(result.content.decode("latin-1"), newline=""))
    seen = 0
    for row in rows:
        if not row:
            continue
        if len(row) != 21 or not row[0].startswith("250"):
            raise _foreign(result)
        seen += 1
        text = [" ".join(value.split()) for value in row]
        yield Licence(
            name=text[1],
            also=text[2],
            kind=text[0].partition(" ")[2],
            number=text[17] or text[11],
            status=", ".join(value for value in text[12:14] if value),
            expires=_day(text[16]),
            issued=None,
            city=text[7].title(),
            state=text[8],
            zip=text[9][:5],
            record_url=result.url,
            county=text[10],
        )
    if not seen:
        raise _foreign(result)


async def _florida(asked: LicenceSearch, ask: Ask) -> Found:
    result = await ask(_FLORIDA_FILE)

    def read() -> tuple[Licence, ...]:
        return tuple(row for row in _florida_rows(result) if _fits(row, asked))

    return Found(await asyncio.to_thread(read), _stamp(result), (result.url,))


async def read_licences(asked: LicenceSearch, http: HttpGateway, provider: str) -> Found:
    register = REGISTERS[asked.state]

    async def ask(url: str, params: dict[str, str] | None = None) -> HttpResult:
        result = await http.get(
            url,
            allowed_hosts=(register.host,),
            params=params,
            timeout_seconds=_TIMEOUT_SECONDS,
            max_bytes=40_000_000,
        )
        ensure_success(result, provider=provider)
        return result

    if asked.state == "VA":
        return await _virginia(asked, ask)
    if asked.state == "FL":
        return await _florida(asked, ask)
    return await _table(asked, register, ask)


def notes(asked: LicenceSearch, found: int) -> list[JsonValue]:
    register = REGISTERS[asked.state]
    said: list[JsonValue] = [
        f"In {asked.state}, renting homes for other owners for pay takes {register.licence} "
        f"({register.law}). There is no separate property manager licence in this list.",
        "The licence does not show that the firm manages rentals, or how many. Firms that only "
        "sell homes hold the same licence, and a company that manages only its own homes needs "
        "none.",
        "A city business licence or an entry in the company register is no professional licence.",
        "Managers of owners' associations can need another licence. This list does not show it.",
    ]
    if not found:
        said.insert(
            0,
            "No firm in this list fits. That does not show that the company has no licence. It can "
            "be licensed under its legal name, another name or the name of its broker, or in "
            f"another state. Search again with fewer words, or check at {register.page}.",
        )
    return said
