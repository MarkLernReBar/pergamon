"""Officers, pay, vendors and finances from the Form 990 returns nonprofits file with the IRS.

GivingTuesday publishes a copy of every electronic return it holds as one XML file, plus an index
of all of them. The index is a 3 GB CSV or a 1.4 GB Parquet file, and neither is in EIN order. The
Parquet file stores each column apart, so this module asks for the few columns a question needs
(about 10 MB for each million returns) and unpacks them here. The answers themselves always come
from the return.
"""

from __future__ import annotations

import asyncio
import io
import math
import re
import unicodedata
import zlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast
from xml.etree.ElementTree import Element, ParseError

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring, iterparse
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, ensure_success, note_unread
from pergamon.primitives import Award, Filing, Link, Organization, Person, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file
from pergamon.providers.nonprofit_grants import CAPABILITY as GRANT_SEARCH
from pergamon.providers.nonprofit_grants import GrantSearch, GrantTable
from pergamon.providers.utils import if_read, site_fields

HOST = "gt990datalake-rawdata.s3.amazonaws.com"
ALLOWED_HOSTS = (HOST,)
PROVIDER = "nonprofit-filings"
_ROOT = f"https://{HOST}"
_INDEX_PREFIX = "Indices/990xmls/index_all_years_efiledata_xmls_created_on_"
_PIECE_BYTES = 8_000_000
_MAX_RETURN_BYTES = 200_000_000
_TIMEOUT_SECONDS = 120.0
_FOOTER_BYTES = 262_144
# The start of a return, which holds the filer's address.
_HEAD_BYTES = 8_000
# Organizations whose address is read when the index gives another state or none.
_ADDRESS_CHECKS = 25
# Older years take about 500 MB in memory, so they are dropped this long after their last use.
_OLDER_SECONDS = 600.0
_COLUMNS = (
    "EIN",
    "ObjectId",
    "FormType",
    "TaxYear",
    "TaxPeriodEndDate",
    "DocStatus",
    "OrganizationName",
    "TotalRevenueCY",
    "TotalAssetsBkEOY",
    "LegalDomicileState",
    "Website",
)

FormType = Literal["990", "990EZ", "990PF", "990T"]
Role = Literal["officer", "key_employee", "highest_paid_employee", "director_or_trustee", "former"]


# Options

_EIN = re.compile(r"(?<!\d)(\d{2})[-\s]?(\d{7})(?!\d)")
_WEB = re.compile(r"(?i)^(?:https?://)?(?:www\.)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?:[/?#:]\S*)?$")
_EIN_HELP = "Employer Identification Number (EIN), nine digits, such as 53-0196605."


def _read_ein(value: object) -> object:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value).zfill(9)
    found = _EIN.search(value) if isinstance(value, str) else None
    return found[1] + found[2] if found else value


class _Which(BaseModel, extra="forbid", str_strip_whitespace=True):
    ein: str | None = Field(
        default=None,
        pattern=r"^\d{9}$",
        description=f"{_EIN_HELP} Uses the newest return. Find it by name with filings.search.",
    )
    object_id: str | None = Field(
        default=None,
        pattern=r"^\d{18}$",
        description="Number of one return, from filings.search. Give this or an EIN.",
    )
    tax_year: int | None = Field(
        default=None,
        ge=2007,
        le=2100,
        description=(
            "Year the tax period began. Use with an EIN to read an older return. The first call "
            "for a year before 2023 can take 30 seconds."
        ),
    )

    _ein = field_validator("ein", mode="before")(_read_ein)

    @field_validator("object_id", mode="before")
    @classmethod
    def read_link(cls, value: object) -> object:
        found = re.search(r"(?<!\d)\d{18}(?!\d)", value) if isinstance(value, str) else None
        return found[0] if found else value

    @model_validator(mode="after")
    def check_which(self) -> _Which:
        if (self.ein is None) == (self.object_id is None):
            raise ValueError("Give an ein or an object_id, not both")
        if self.object_id and self.tax_year:
            raise ValueError("Leave tax_year out when you give an object_id")
        return self


class FilingSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    ein: str | None = Field(
        default=None,
        pattern=r"^\d{9}$",
        description=f"{_EIN_HELP} Lists that organization's returns, newest first.",
    )
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=150,
        description=(
            "Words in the organization's name, in any order, such as feeding america. A website "
            "such as example.org also works if any return lists it. Gives one row for each "
            "organization, large ones first when names are about as close."
        ),
    )
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Two-letter state where the organization is or was formed. Use with a name.",
    )
    tax_year: int | None = Field(
        default=None,
        ge=2007,
        le=2100,
        description=(
            "Year the tax period began. A year that ends in June 2025 is tax year 2024. The first "
            "call for a year before 2023 can take 30 seconds."
        ),
    )
    all_years: bool = Field(
        default=False,
        description=(
            "List every return since 2007 for an EIN. With a name, also find organizations that "
            "stopped filing before 2023. The first such call can take 40 seconds."
        ),
    )
    form_type: FormType | None = Field(
        default=None,
        description=(
            "990 is the full form. 990EZ is the short form. 990PF is for private foundations. "
            "990T reports business income and has no officers or pay."
        ),
    )
    limit: int = Field(default=10, ge=1, le=25, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=500_000, description="Rows to skip, for paging.")

    _ein = field_validator("ein", mode="before")(_read_ein)

    @model_validator(mode="after")
    def check_scope(self) -> FilingSearch:
        if self.name and not self.ein:
            # An EIN, or a link that holds one, in the wrong field still names one organization.
            bare = re.fullmatch(r"(?i)(?:ein\W*)?\d{2}[-\s]?\d{7}", self.name)
            found = _EIN.search(self.name) if bare or "://" in self.name else None
            if found:
                self.ein, self.name = found[1] + found[2], None
        if (self.ein is None) == (self.name is None):
            raise ValueError("Give an ein or a name, not both")
        if self.ein and self.state:
            raise ValueError("Leave state out when you give an ein")
        if self.all_years and self.tax_year:
            raise ValueError("Give tax_year or all_years, not both")
        if self.name and not re.search(r"[A-Za-z0-9]", self.name):
            raise ValueError("name needs letters or digits")
        return self


class OfficerList(_Which):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Words in a person's name or title, such as cfo, chief financial or smith.",
    )
    role: Role | None = Field(
        default=None,
        description=(
            "Only people with this box ticked. Short forms and foundations do not split officers "
            "from directors, so both match there."
        ),
    )
    min_pay: int | None = Field(
        default=None,
        ge=1,
        le=1_000_000_000,
        description="Smallest total pay in dollars, from the organization and related ones.",
    )
    sort: Literal["role", "pay", "as_filed"] = Field(
        default="role",
        description=(
            "role puts officers first, then key employees, highest paid employees, directors and "
            "former staff, each by pay. pay sorts everyone by pay."
        ),
    )
    limit: int = Field(default=50, ge=1, le=200, description="People to return.")
    offset: int = Field(default=0, ge=0, le=100_000, description="People to skip, for paging.")


class _RowList(_Which):
    query: str | None = Field(default=None, min_length=2, max_length=100)
    limit: int = Field(default=50, ge=1, le=200, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=500_000, description="Rows to skip, for paging.")


def _query(description: str) -> Any:
    return Field(default=None, min_length=2, max_length=100, description=description)


class ContractorList(_RowList):
    query: str | None = _query("Words in the vendor's name or service, such as construction.")


class GrantList(_RowList):
    query: str | None = _query(
        "Words in the recipient's name, purpose, city or state, or its EIN, such as food bank."
    )


class AffiliateList(_RowList):
    query: str | None = _query("Words in the name, activity, city or state, such as real estate.")


class FacilityList(_RowList):
    query: str | None = _query("Words in the name, type, city or state, such as imaging.")


class OrganizationGet(_Which):
    pass


# The index: a Parquet file with Snappy pages of text


def _varint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, at
        shift += 7


def _thrift(data: bytes, at: int) -> tuple[dict[int, Any], int]:
    """Read one Thrift compact struct, the format of Parquet headers, as {field: value}."""
    fields: dict[int, Any] = {}
    last = 0
    while True:
        head = data[at]
        at += 1
        if not head:
            return fields, at
        if head >> 4:
            last += head >> 4
        else:
            raw, at = _varint(data, at)
            last = (raw >> 1) ^ -(raw & 1)
        fields[last], at = _thrift_value(data, at, head & 15)


def _thrift_value(data: bytes, at: int, kind: int) -> tuple[Any, int]:
    if kind in (1, 2):
        return kind == 1, at
    if kind == 3:
        return data[at], at + 1
    if kind in (4, 5, 6):
        raw, at = _varint(data, at)
        return (raw >> 1) ^ -(raw & 1), at
    if kind == 8:
        size, at = _varint(data, at)
        return data[at : at + size], at + size
    if kind == 9:
        head = data[at]
        count, at = (head >> 4, at + 1) if head >> 4 < 15 else _varint(data, at + 1)
        items = []
        for _ in range(count):
            item, at = _thrift_value(data, at, head & 15)
            items.append(item)
        return items, at
    if kind == 12:
        return _thrift(data, at)
    raise ValueError(f"unknown Thrift type {kind}")


def _unsnappy(data: bytes) -> bytes:
    size, at = _varint(data, 0)
    out = bytearray()
    end = len(data)
    while at < end:
        tag = data[at]
        kind = tag & 3
        length = (tag >> 2) + 1
        if kind == 2:
            back = data[at + 1] | data[at + 2] << 8
            at += 3
        elif kind == 0:
            at += 1
            if length > 60:
                wide = length - 60
                length = int.from_bytes(data[at : at + wide], "little") + 1
                at += wide
            out += data[at : at + length]
            at += length
            continue
        elif kind == 1:
            length = (tag >> 2 & 7) + 4
            back = (tag & 0xE0) << 3 | data[at + 1]
            at += 2
        else:
            back = int.from_bytes(data[at + 1 : at + 5], "little")
            at += 5
        if back > length:
            out += out[-back : length - back]
        else:
            out += (out[-back:] * (length // back + 1))[:length]
    if len(out) != size:
        raise ValueError("a compressed page is cut off")
    return bytes(out)


_BITS = [[byte >> n & 1 for n in range(8)] for byte in range(256)]


def _levels(data: bytes, width: int, count: int) -> list[int]:
    """Read Parquet's mix of repeated and bit-packed integers."""
    values: list[int] = []
    at, mask = 0, (1 << width) - 1
    shifts = [width * n for n in range(8)]
    while len(values) < count:
        head, at = _varint(data, at)
        if head & 1 and width == 1:
            for byte in data[at : at + (head >> 1)]:
                values += _BITS[byte]
            at += head >> 1
        elif head & 1:
            for _ in range(head >> 1):
                packed = int.from_bytes(data[at : at + width], "little")
                at += width
                values += [packed >> shift & mask for shift in shifts]
        else:
            size = (width + 7) // 8
            values += [int.from_bytes(data[at : at + size], "little")] * (head >> 1)
            at += size
    return values[:count]


def _strings(data: bytes, count: int) -> list[bytes]:
    """Values that each follow their length in four bytes."""
    # Lengths under 256 end in three zero bytes, which makes a split much faster than a loop.
    parts = data.split(b"\0\0\0")
    if count and len(parts) == count + 1 and b"\0\0\0\0" not in data:
        return [part[:-1] for part in parts[1:-1]] + parts[-1:]
    values = []
    at = 0
    for _ in range(count):
        size = int.from_bytes(data[at : at + 4], "little")
        at += 4 + size
        values.append(data[at - size : at])
    if at != len(data):
        raise ValueError("a page has the wrong length")
    return values


@dataclass(frozen=True, slots=True)
class _PageOf:
    first_row: int
    rows: int
    plain: bool
    start: int
    end: int
    highest: bytes | None


class _Column:
    """One column of one part of the index. Pages are unpacked when they are asked for."""

    def __init__(self, data: bytes, rows: int, compressed: bool) -> None:
        self._data, self._compressed = data, compressed
        self._dictionary = b""
        self._kept: dict[int, bytes] = {}
        self.pages: list[_PageOf] = []
        at = row = 0
        while at < len(data):
            head, start = _thrift(data, at)
            at = start + head[3]
            if head[1] == 2:
                self._dictionary, self._count = self._open(start, at), head[7][1]
            elif head[1] == 0:
                count, encoding = head[5][1], head[5][2]
                if encoding not in (0, 2, 8):
                    raise ValueError(f"unknown encoding {encoding}")
                highest = head[5].get(5, {}).get(5)
                self.pages.append(_PageOf(row, count, encoding == 0, start, at, highest))
                row += count
            else:
                raise ValueError(f"unknown page type {head[1]}")
        if row != rows or at != len(data):
            raise ValueError(f"has {row} rows, not {rows}")

    def _open(self, start: int, end: int) -> bytes:
        data = self._data[start:end]
        return _unsnappy(data) if self._compressed else data

    def _words(self) -> list[bytes]:
        """The dictionary. A list of small values takes much memory, so it is not kept."""
        return _strings(self._dictionary, self._count) if self._dictionary else []

    def lines(self, page: _PageOf, words: list[bytes]) -> bytes:
        """The values of a page, one on each line. A missing value is an empty line."""
        data = self._open(page.start, page.end)
        body = 4 + int.from_bytes(data[:4], "little")
        present = _levels(data[4:body], 1, page.rows)
        count, data = sum(present), data[body:]
        if not page.plain:
            values = [words[n] for n in _levels(data[1:], data[0], count)] if count else []
        elif count == page.rows and (
            data.count(data[:4]) == count
            and len(data) == count * (4 + int.from_bytes(data[:4], "little"))
        ):
            return data.replace(data[:4], b"\n")[1:]
        else:
            values = _strings(data, count)
        if count < page.rows:
            given = iter(values)
            values = [next(given) if here else b"" for here in present]
        text = b"\n".join(values)
        if text.count(b"\n") != page.rows - 1:
            raise ValueError("has a line break inside a value")
        return text

    def all_lines(self, wanted: Sequence[range] | None, filler: bytes) -> bytes:
        """The whole column. Pages outside the wanted rows hold only filler."""
        words = self._words()
        return b"\n".join(
            self.lines(page, words)
            if wanted is None
            or any(r.start < page.first_row + page.rows and page.first_row < r.stop for r in wanted)
            else b"\n".join([filler] * page.rows)
            for page in self.pages
        )

    def at(self, rows: Sequence[int]) -> dict[int, str]:
        """The values of the given rows, which must be in order."""
        found: dict[int, str] = {}
        words: list[bytes] | None = None
        wanted = iter(rows)
        row = next(wanted, None)
        for number, page in enumerate(self.pages):
            if row is None:
                break
            if row >= page.first_row + page.rows:
                continue
            if number not in self._kept:
                words = self._words() if words is None else words
                self._kept[number] = zlib.compress(self.lines(page, words), 1)
            values = zlib.decompress(self._kept[number]).split(b"\n")
            while row is not None and row < page.first_row + page.rows:
                found[row] = values[row - page.first_row].decode("utf-8", "replace")
                row = next(wanted, None)
        return found


@dataclass(frozen=True, slots=True)
class _Part:
    number: int
    rows: int
    first_year: int
    last_year: int
    columns: dict[str, tuple[int, int, bool]]


@dataclass(frozen=True, slots=True)
class _Row:
    """One return, as the index lists it."""

    ein: str
    object_id: str
    form_type: str
    tax_year: int
    period_end: str
    status: str

    @property
    def received(self) -> str:
        """The ID holds the year and the day of the year the IRS received the return."""
        return self.object_id[:4] + self.object_id[5:8]

    @property
    def amended(self) -> bool:
        return "Amended" in self.status

    @property
    def order(self) -> tuple[str, bool, str, bool, str]:
        """Newest period first, then the last one received, then the amended one."""
        final = self.form_type != "990T"
        return self.period_end, final, self.received, self.amended, self.object_id


class _Index:
    def __init__(
        self, http: HttpGateway, settings: Settings, key: str, size: int, date: str
    ) -> None:
        self._http = http
        self._piece = min(_PIECE_BYTES, settings.max_response_bytes)
        self.url, self._size, self.date = f"{_ROOT}/{key}", size, date
        self._memory, self._older = Memory(), Memory()
        self._timer: asyncio.TimerHandle | None = None
        # Unpacking is work for one processor, so more columns at once only take more memory.
        self._turn = asyncio.Semaphore(3)
        self._version: str | None = None
        self.replaced = False
        self.parts: list[_Part] = []

    async def _read(self, start: int, size: int) -> bytes:
        async def piece(at: int) -> bytes:
            wanted = min(self._piece, start + size - at)
            result = await self._http.get(
                self.url,
                allowed_hosts=ALLOWED_HOSTS,
                headers={"Range": f"bytes={at}-{at + wanted - 1}", "Accept-Encoding": "identity"},
                timeout_seconds=_TIMEOUT_SECONDS,
            )
            version = result.header("etag")
            self.replaced |= result.status_code in (404, 416)
            ensure_success(result, provider=PROVIDER)
            if result.status_code != 206 or len(result.content) != wanted:
                raise UpstreamError(f"{PROVIDER} sent a cut-off part of its index. Try again.")
            if self._version not in (None, version):
                self.replaced = True
                raise UpstreamError(f"{PROVIDER} replaced its index during the read. Try again.")
            self._version = version
            return result.content

        return b"".join(await asyncio.gather(*map(piece, range(start, start + size, self._piece))))

    async def open(self) -> _Index:
        size = min(_FOOTER_BYTES, self._size)
        tail = await self._read(self._size - size, size)
        length = int.from_bytes(tail[-8:-4], "little")
        if tail[-4:] != b"PAR1":
            raise UpstreamError(f"{PROVIDER} index is not a Parquet file")
        if length + 8 > size:
            tail = await self._read(self._size - length - 8, length + 8)
        try:
            groups = _thrift(tail[-length - 8 : -8], 0)[0][4]
            self.parts = [self._part(n, group) for n, group in enumerate(groups)]
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise UpstreamError(f"{PROVIDER} index has a new layout this reader lacks") from exc
        return self

    @staticmethod
    def _part(number: int, group: dict[int, Any]) -> _Part:
        columns, years = {}, (0, 0)
        for meta in (column[3] for column in group[1]):
            name = b".".join(meta[3]).decode()
            if name not in _COLUMNS:
                continue
            if meta[4] not in (0, 1) or meta[1] != 6:
                raise UpstreamError(f"{PROVIDER} index stores the {name} column in a new way")
            start = min(meta[9], meta.get(11) or meta[9])
            columns[name] = (start, meta[7], meta[4] == 1)
            if name == "TaxYear":
                stats = meta[12]
                years = int(stats.get(6) or stats[2]), int(stats.get(5) or stats[1])
        missing = [name for name in _COLUMNS if name not in columns]
        if missing:
            raise UpstreamError(f"{PROVIDER} index has no {', '.join(missing)} column")
        return _Part(number, group[3], *years, columns)

    @property
    def last_year(self) -> int:
        return max(part.last_year for part in self.parts)

    @property
    def recent(self) -> list[_Part]:
        return [part for part in self.parts if part.last_year >= self.last_year - 1]

    @property
    def floor(self) -> int:
        """The first tax year for which the recent parts hold every return in the index."""
        rest = [part.last_year for part in self.parts if part.last_year < self.last_year - 1]
        return max(rest) + 1 if rest else min(part.first_year for part in self.parts)

    def _memory_of(self, part: _Part, recent: bool) -> Memory:
        if recent and part.last_year >= self.last_year - 1:
            return self._memory
        if self._timer:
            self._timer.cancel()
        self._timer = asyncio.get_running_loop().call_later(_OLDER_SECONDS, self._forget)
        return self._older

    def _forget(self) -> None:
        self._older = Memory()
        free_memory()

    async def _column(self, part: _Part, name: str) -> _Column:
        start, size, compressed = part.columns[name]
        data = await self._read(start, size)
        try:
            return _Column(data, part.rows, compressed)
        except (IndexError, KeyError, ValueError) as exc:
            raise UpstreamError(f"{PROVIDER} index column {name} cannot be read: {exc}") from exc

    async def _recent_rows(self, part: _Part) -> list[range]:
        """Rows that can hold a tax year in the recent range, from the page headers."""
        years = await self._memory.remember(
            f"{part.number}:TaxYear", lambda: self._column(part, "TaxYear")
        )
        return [
            range(page.first_row, page.first_row + page.rows)
            for page in years.pages
            if page.highest is None or int(page.highest) >= self.floor
        ]

    async def lines(self, part: _Part, name: str, recent: bool = True) -> bytes:
        """A column with one value on each line. With recent, older pages are left blank."""
        # Names and websites of older years are large and seldom asked for, so they stay packed.
        packed = not recent and name != "EIN"

        async def build() -> bytes:
            wanted = await self._recent_rows(part) if recent else None
            filler = b" " * 9 if name == "EIN" else b""
            async with self._turn:
                column = await self._column(part, name)
                try:
                    text = await asyncio.to_thread(column.all_lines, wanted, filler)
                except (IndexError, ValueError) as exc:
                    raise UpstreamError(
                        f"{PROVIDER} index column {name} cannot be read: {exc}"
                    ) from exc
                await asyncio.to_thread(free_memory)
            if name == "EIN" and len(text) != part.rows * 10 - 1:
                raise UpstreamError(f"{PROVIDER} index has EINs that are not nine digits")
            if name != "EIN":
                text = _plain_name(text) if name == "OrganizationName" else text.lower()
            return await asyncio.to_thread(zlib.compress, text, 1) if packed else text

        kept = self._memory_of(part, recent)
        text = await kept.remember(f"{part.number}:{name}:{recent}", build)
        return await asyncio.to_thread(zlib.decompress, text) if packed else text

    async def values(self, part: _Part, name: str, rows: Sequence[int]) -> dict[int, str]:
        column = await self._memory_of(part, True).remember(
            f"{part.number}:{name}", lambda: self._column(part, name)
        )
        try:
            return await asyncio.to_thread(column.at, rows)
        except (IndexError, ValueError) as exc:
            raise UpstreamError(f"{PROVIDER} index column {name} cannot be read: {exc}") from exc

    async def returns(
        self, ein: str, tax_year: int | None = None, every: bool = False
    ) -> list[_Row]:
        """Returns of one organization, newest first, for one year, every year or recent years."""
        old = every or (tax_year is not None and tax_year < self.floor)
        parts = self.parts if old else self.recent
        if tax_year:
            parts = [part for part in parts if part.first_year <= tax_year <= part.last_year]
        listed = await asyncio.gather(*(self._find(part, ein, not old) for part in parts))
        found = {row.object_id: row for rows in listed for row in rows}
        first = 0 if every else tax_year or self.floor
        kept = [r for r in found.values() if r.tax_year >= first and tax_year in (None, r.tax_year)]
        return sorted(kept, key=lambda row: row.order, reverse=True)

    async def _find(self, part: _Part, ein: str, recent: bool) -> list[_Row]:
        eins, wanted = await self.lines(part, "EIN", recent), ein.encode()
        numbers, at = [], eins.find(wanted)
        while at >= 0:
            numbers.append(at // 10)
            at = eins.find(wanted, at + 10)
        if not numbers:
            return []
        ids, forms, years, ends, status = await asyncio.gather(
            *(self.values(part, name, numbers) for name in _COLUMNS[1:6])
        )
        return [
            _Row(ein, ids[n], forms[n], int(years[n] or 0), ends[n], status[n]) for n in numbers
        ]


# Names

_STATES = dict(
    pair.split(":")
    for pair in (
        "ALABAMA:AL|ALASKA:AK|ARIZONA:AZ|ARKANSAS:AR|CALIFORNIA:CA|COLORADO:CO|CONNECTICUT:CT|"
        "DELAWARE:DE|FLORIDA:FL|GEORGIA:GA|HAWAII:HI|IDAHO:ID|ILLINOIS:IL|INDIANA:IN|IOWA:IA|"
        "KANSAS:KS|KENTUCKY:KY|LOUISIANA:LA|MAINE:ME|MARYLAND:MD|MASSACHUSETTS:MA|MICHIGAN:MI|"
        "MINNESOTA:MN|MISSISSIPPI:MS|MISSOURI:MO|MONTANA:MT|NEBRASKA:NE|NEVADA:NV|"
        "NEW HAMPSHIRE:NH|NEW JERSEY:NJ|NEW MEXICO:NM|NEW YORK:NY|NORTH CAROLINA:NC|"
        "NORTH DAKOTA:ND|OHIO:OH|OKLAHOMA:OK|OREGON:OR|PENNSYLVANIA:PA|RHODE ISLAND:RI|"
        "SOUTH CAROLINA:SC|SOUTH DAKOTA:SD|TENNESSEE:TN|TEXAS:TX|UTAH:UT|VERMONT:VT|VIRGINIA:VA|"
        "WASHINGTON:WA|WEST VIRGINIA:WV|WISCONSIN:WI|WYOMING:WY|DISTRICT OF COLUMBIA:DC|"
        "PUERTO RICO:PR"
    ).split("|")
)
# Two-letter codes that are also words or common short forms.
_WORD_CODES = {"IN", "OR", "ME", "OK", "HI", "OH", "LA", "DE", "ID", "MA", "PA", "AL", "CO", "MT"}
# Words that searches leave out. The small ones still count in how close a name is, so Partners
# for Health is not the same name as Partners in Health.
_SMALL = {"FOR", "IN", "A", "AN"}
_NOISE = _SMALL | set(
    "THE OF AND INC INCORPORATED CORP CORPORATION CO COMPANY LLC LTD LIMITED NFP".split()
)
# The index drops commas and dots, so some names end in SOCIETYINC or DONORSCHOOSEORG.
_GLUED = "(?:INC|ORG|LLC|LTD|CORP)"
_SAME = tuple(
    tuple(line.split("|"))
    for line in (
        "YMCA|YOUNG MENS CHRISTIAN ASSOCIATION|YOUNG MENS CHRISTIAN ASSN|"
        "YOUNG MENS CHRISTIAN ASSOC|YOUNG MENS CHRISTIAN ASSO|Y M C A",
        "YWCA|YOUNG WOMENS CHRISTIAN ASSOCIATION|YOUNG WOMENS CHRISTIAN ASSN|"
        "YOUNG WOMENS CHRISTIAN ASSOC|YOUNG WOMENS CHRISTIAN ASSO|Y W C A",
        "YMHA|YOUNG MENS HEBREW ASSOCIATION",
        "ACLU|AMERICAN CIVIL LIBERTIES UNION",
        "ASPCA|AMERICAN SOCIETY FOR THE PREVENTION OF CRUELTY TO ANIMALS|"
        "AMERICAN SOCIETY FOR PREVENTION OF CRUELTY TO ANIMALS",
        "SPCA|SOCIETY FOR THE PREVENTION OF CRUELTY TO ANIMALS|"
        "SOCIETY FOR PREVENTION OF CRUELTY TO ANIMALS",
        "NAACP|NATIONAL ASSOCIATION FOR THE ADVANCEMENT OF COLORED PEOPLE",
        "VFW|VETERANS OF FOREIGN WARS",
        "MIT|MASSACHUSETTS INSTITUTE OF TECHNOLOGY",
        "WWF|WORLD WILDLIFE FUND",
        "NRA|NATIONAL RIFLE ASSOCIATION",
        "NPR|NATIONAL PUBLIC RADIO",
        "PBS|PUBLIC BROADCASTING SERVICE",
        "MOMA|MUSEUM OF MODERN ART",
        "JDRF|JUVENILE DIABETES RESEARCH FOUNDATION|BREAKTHROUGH T1D",
        "UNCF|UNITED NEGRO COLLEGE FUND",
        "WALMART|WAL MART",
        "DOCTORS WITHOUT BORDERS|MEDECINS SANS FRONTIERES",
        "CARE|COOPERATIVE FOR ASSISTANCE AND RELIEF EVERYWHERE",
        "PETA|PEOPLE FOR THE ETHICAL TREATMENT OF ANIMALS",
        "NCAA|NATIONAL COLLEGIATE ATHLETIC ASSOCIATION",
        "USO|UNITED SERVICE ORGANIZATIONS",
        "DAV|DISABLED AMERICAN VETERANS",
        "MS SOCIETY|MULTIPLE SCLEROSIS SOCIETY",
        "NRDC|NATURAL RESOURCES DEFENSE COUNCIL",
        "SPLC|SOUTHERN POVERTY LAW CENTER",
        "MADD|MOTHERS AGAINST DRUNK DRIVING",
        "ADL|ANTI DEFAMATION LEAGUE",
        "NYU|NEW YORK UNIVERSITY",
        "CHOP|CHILDRENS HOSPITAL OF PHILADELPHIA",
        "IEEE|INSTITUTE OF ELECTRICAL AND ELECTRONICS ENGINEERS",
        "SEIU|SERVICE EMPLOYEES INTERNATIONAL UNION",
        "AFSCME|AMERICAN FEDERATION OF STATE COUNTY AND MUNICIPAL EMPLOYEES|"
        "AMERICAN FEDERATION OF STATE COUNTY MUNICIPAL EMPLOYEES",
        "EASTERSEALS|EASTER SEALS",
        "USA|UNITED STATES OF AMERICA|U S A",
        "NEW YORK|NEWYORK|NY",
        "BROTHERS|BROS",
        "PTA|PARENT TEACHER ASSOCIATION|PARENT TEACHERS ASSOCIATION",
        "PTO|PARENT TEACHER ORGANIZATION|PARENT TEACHERS ORGANIZATION",
        "HEALTHCARE|HEALTH CARE",
        "FOODBANK|FOOD BANK",
        "SAINT|ST",
        "MOUNT|MT",
        "FORT|FT",
        "ASSOCIATION|ASSN|ASSOC|ASSO",
        "NATIONAL|NATL",
        "INTERNATIONAL|INTL",
        "AMERICAN|AMER",
        "FOUNDATION|FDN|FNDN|FNDTN",
        "UNIVERSITY|UNIV",
        "CENTER|CENTRE|CTR",
        "HOSPITAL|HOSP",
        "SOCIETY|SOC",
        "COUNTY|CNTY",
        "DEPARTMENT|DEPT",
        "COMMUNITY|CMNTY|COMM",
        "MEMORIAL|MEM",
        "SERVICE|SERVICES|SERV|SVC|SVCS",
        "ORGANIZATION|ORG",
        "INSTITUTE|INST",
        "GREATER|GTR",
        "CHAPTER|CHAP|CH",
    )
)
_GROUP_OF = {phrase: n for n, phrases in enumerate(_SAME) for phrase in phrases}
_PHRASES = re.compile(
    r"\b(?:"
    + "|".join(p.replace(" ", " +") for p in sorted(_GROUP_OF, key=len, reverse=True))
    + r")\b"
)
_PLAIN = bytes(
    ord(chr(n).upper()) if n < 128 and chr(n).isalnum() else n if n in (10,) or n > 127 else 32
    for n in range(256)
)


def _plain_name(text: bytes) -> bytes:
    """Capital letters and digits only. "St. Jude's" becomes "ST JUDES"."""
    return text.replace(b". ", b" ").translate(_PLAIN, b"'`.")


def _plain(text: str) -> str:
    """The same for any text, with accents removed."""
    text = text.replace("\u2019", "'").replace("\u2018", "'").replace("\n", " ")
    text = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return _plain_name(text.encode()).decode()


def _words(name: str, noise: Iterable[str] = _NOISE) -> list[str]:
    """The words of a name. A known short form becomes its group number after a "#"."""
    grouped = _PHRASES.sub(lambda m: f" #{_GROUP_OF[' '.join(m[0].split())]} ", _plain(name))
    return [word for word in grouped.split() if word not in noise]


def _forms(word: str) -> list[str]:
    if word.startswith("#"):
        return list(_SAME[int(word[1:])])
    # A plural or possessive S is optional in both directions.
    return [word[:-1] if len(word) > 3 and word[-1] == "S" and word[-2] != "S" else word]


def _match_lines(text: bytes, words: Sequence[str]) -> dict[int, bytes]:
    """Line numbers and lines that hold every word."""
    forms = [[form.encode() for form in _forms(word)] for word in words]
    tests = [
        re.compile(
            rb"\b(?:"
            + b"|".join(f.replace(b" ", b" +") for f in each)
            + rb")(?: ?S)?%b?\b" % _GLUED.encode()
        )
        for each in forms
    ]
    # Look for the rarest word, then test the lines that hold it.
    rarest = min(forms, key=lambda each: sum(text.count(f.split()[0]) for f in each))
    return _lines_with(text, {f.split()[0] for f in rarest}, tests)


def _lines_with(
    text: bytes, needles: Iterable[bytes], tests: Sequence[re.Pattern[bytes]]
) -> dict[int, bytes]:
    """Line numbers and lines that hold one of the needles and pass every test."""
    starts: dict[int, bytes] = {}
    for form in needles:
        at = text.find(form)
        while at >= 0:
            end = text.find(b"\n", at)
            end = len(text) if end < 0 else end
            start = text.rfind(b"\n", 0, at) + 1
            line = text[start:end]
            if all(test.search(line) for test in tests):
                starts[start] = line
            at = text.find(form, end)
    found, number, last = {}, 0, 0
    for start in sorted(starts):
        number += text.count(b"\n", last, start)
        found[number], last = starts[start], start
    return found


def _match_sites(text: bytes, domain: str) -> dict[int, bytes]:
    """Line numbers and lines with a website at the domain. A subdomain is another site."""
    whole = re.compile(rb"(?<![a-z0-9.-])(?:www\.)?%b(?![a-z0-9.-])" % re.escape(domain.encode()))
    return _lines_with(text, [domain.encode()], [whole])


_MATCHES = (
    "same name",
    "name begins with these words",
    "name contains these words",
    "name contains these words in another order",
    "same website",
)


# How a name matched, the text that matched, which can be an earlier name, and its tax year.
_Match = tuple[str, str, int]
_SUMMARY = (
    "object_id ein name also_known_as form_type tax_year period_begin period_end return_timestamp "
    "amended final_return first_return address in_care_of address_note phone website web_page "
    "website_text revenue expenses assets employees return_url"
).split()


def _closeness(name: str, line: bytes) -> int:
    """The place in _MATCHES. A smaller number is a closer name."""

    def parts(text: str, noise: set[str]) -> list[str]:
        text = re.sub(rf"(?i)(?<=\w{{3}}){_GLUED}\b", "", text)
        return [_forms(word)[0] for word in _words(text, noise)]

    asked = parts(name, _NOISE - _SMALL)
    # A small word the search leaves out does not count against a name.
    named = parts(line.decode("utf-8", "replace"), _NOISE - set(asked))
    if named[: len(asked)] == asked:
        return int(len(named) > len(asked))
    left = iter(named)
    return 2 if all(word in left for word in asked) else 3


def _score(level: int, size: float) -> float:
    """Lower is better. A closer name beats another that has less than 20 times the revenue."""
    return 1.3 * level - math.log10(max(size, 10_000))


def _split_state(name: str) -> tuple[str, str, bool] | None:
    """Read a state at the end of a name: the rest, its code, and whether it can only be one."""
    match = re.fullmatch(r"(?i)(.*?\S)[\s,]+(?:in\s+)?\(?([a-z]{2})\)?", name)
    if match and match[2].upper() in _STATES.values():
        code = match[2].upper()
        typed = bool(re.search(r",\s*\(?..\)?$", name)) or (
            match[2].isupper() and not name.isupper()
        )
        return match[1].rstrip(" ,("), code, typed or code not in _WORD_CODES
    # Longest first, so West Virginia is not read as Virginia.
    for state in sorted(_STATES, key=len, reverse=True):
        match = re.fullmatch(rf"(?i)(.*?\S)[\s,]+(?:in\s+)?\(?{state}\)?", name)
        if match:
            return match[1].rstrip(" ,("), _STATES[state], False
    return None


# Returns

_FIRM = re.compile(
    r"(?i)\b(?:llc|l\.l\.c|llp|inc|corp|co|company|ltd|lp|pllc|pc|p\.c|pa|bank|trust|group|"
    r"associates|assoc|partners|partnership|services|solutions|university|foundation|corporation|"
    r"management|construction|consulting|staffing|insurance|systems|medical|medicine|hospital|"
    r"health\w*|centers?|school|association|properties|holdings|capital|investments|security)\b"
)
# In a list of officers PA and MD follow a person's name, and some filers put every person in the
# field for firms. So only these words make an officer a firm.
_TRUSTEE_FIRM = re.compile(
    r"(?i)\b(?:llc|llp|inc|corp|corporation|company|trust|bank|group|foundation|university|"
    r"fargo|mellon)\b"
)
_HOME = "This may be a home address."
_PRIVATE = "This may be a private person."
_BLANK = {"", "N/A", "NA", "N.A.", "NONE", "NULL"}
_FORMS = {"IRS990": "990", "IRS990EZ": "990EZ", "IRS990PF": "990PF", "IRS990T": "990T"}
# Lists that can hold over 100,000 rows. Each row is read and dropped, which keeps a 60 MB return
# small in memory. Only the grants are of use, and only to grants.list.
_GRANTS = {
    "RecipientTable": "paid",
    "GrantOrContributionPdDurYrGrp": "paid",
    "GrantOrContriPaidDuringYear": "paid",
    "GrantOrContriApprvForFutGrp": "approved_for_later",
    "GrantOrContriApprovedForFuture": "approved_for_later",
}
_LONG_LISTS = {*_GRANTS, "CapGainsLossTxInvstIncmDetail"}

# Each path lists the names used since 2013 and then the older ones.
_FACTS: dict[str, dict[str, str]] = {
    "990": {
        "revenue": "CYTotalRevenueAmt|TotalRevenueCurrentYear",
        "revenue_prior_year": "PYTotalRevenueAmt|TotalRevenuePriorYear",
        "contributions_and_grants": "CYContributionsGrantsAmt|ContributionsGrantsCurrentYear",
        "government_grants": "GovernmentGrantsAmt|GovernmentGrants",
        "program_service_revenue": "CYProgramServiceRevenueAmt|ProgramServiceRevenueCY",
        "investment_income": "CYInvestmentIncomeAmt|InvestmentIncomeCurrentYear",
        "other_revenue": "CYOtherRevenueAmt|OtherRevenueCurrentYear",
        "gross_receipts": "GrossReceiptsAmt|GrossReceipts",
        "expenses": "CYTotalExpensesAmt|TotalExpensesCurrentYear",
        "expenses_prior_year": "PYTotalExpensesAmt|TotalExpensesPriorYear",
        "grants_paid": "CYGrantsAndSimilarPaidAmt|GrantsAndSimilarAmntsCY",
        "salaries_and_benefits": "CYSalariesCompEmpBnftPaidAmt|SalariesEtcCurrentYear",
        "fundraising_expenses": "CYTotalFundraisingExpenseAmt|TotalFundrsngExpCurrentYear",
        "revenue_less_expenses": "CYRevenuesLessExpensesAmt|RevenuesLessExpensesCY",
        "assets": "TotalAssetsEOYAmt|TotalAssetsEOY",
        "liabilities": "TotalLiabilitiesEOYAmt|TotalLiabilitiesEOY",
        "net_assets": "NetAssetsOrFundBalancesEOYAmt|NetAssetsOrFundBalancesEOY",
    },
    "990EZ": {
        "revenue": "TotalRevenueAmt|TotalRevenue",
        "contributions_and_grants": "ContributionsGiftsGrantsEtcAmt|ContributionsGiftsGrantsEtc",
        "program_service_revenue": "ProgramServiceRevenueAmt|ProgramServiceRevenue",
        "membership_dues": "MembershipDuesAmt|MembershipDues",
        "investment_income": "InvestmentIncomeAmt|InvestmentIncome",
        "other_revenue": "OtherRevenueTotalAmt|OtherRevenueTotal",
        "gross_receipts": "GrossReceiptsAmt|GrossReceipts",
        "expenses": "TotalExpensesAmt|TotalExpenses",
        "grants_paid": "GrantsAndSimilarAmountsPaidAmt|GrantsAndSimilarAmountsPaid",
        "salaries_and_benefits": "SalariesOtherCompEmplBnftAmt|SalariesOtherCompEmplBenefits",
        "revenue_less_expenses": "ExcessOrDeficitForYearAmt|ExcessOrDeficitForYear",
        "assets": "Form990TotalAssetsGrp/EOYAmt|TotalAssets/EOY",
        "liabilities": "SumOfTotalLiabilitiesGrp/EOYAmt|SumOfTotalLiabilities/EOY",
        "net_assets": "NetAssetsOrFundBalancesEOYAmt|NetAssetsOrFundBalancesEOY",
    },
    "990PF": {
        "revenue": "R/TotalRevAndExpnssAmt|R/TotalRevenueAndExpenses",
        "contributions_and_grants": "R/ContriRcvdRevAndExpnssAmt|R/ContriReceivedRevAndExpnss",
        "investment_income": "R/TotalNetInvstIncmAmt|R/TotalNetInvestmentIncome",
        "expenses": "R/TotalExpensesRevAndExpnssAmt|R/TotalExpensesRevAndExpnss",
        "grants_paid": "R/ContriPaidRevAndExpnssAmt|R/ContriGiftsPaidRevAndExpnss",
        "assets": "Form990PFBalanceSheetsGrp/TotalAssetsEOYAmt|BalanceSheets/TotalAssetsEOY",
        "assets_market_value": "FMVAssetsEOYAmt|FMVAssetsEOY",
        "liabilities": (
            "Form990PFBalanceSheetsGrp/TotalLiabilitiesEOYAmt|BalanceSheets/TotalLiabilitiesEOY"
        ),
        "net_assets": (
            "Form990PFBalanceSheetsGrp/TotNetAstOrFundBalancesEOYAmt|"
            "BalanceSheets/TotalNetAssetsEOY"
        ),
    },
    "990T": {},
}
_SPENDING: dict[str, dict[str, str]] = {
    "990": {
        "officer_pay": "CompCurrentOfcrDirectorsGrp|CompCurrentOfficersDirectors",
        "other_salaries": "OtherSalariesAndWagesGrp|OtherSalariesAndWages",
        "pension": "PensionPlanContributionsGrp|PensionPlanContributions",
        "employee_benefits": "OtherEmployeeBenefitsGrp|OtherEmployeeBenefits",
        "payroll_taxes": "PayrollTaxesGrp|PayrollTaxes",
        "management_fees": "FeesForServicesManagementGrp|FeesForServicesManagement",
        "legal": "FeesForServicesLegalGrp|FeesForServicesLegal",
        "accounting": "FeesForServicesAccountingGrp|FeesForServicesAccounting",
        "lobbying": "FeesForServicesLobbyingGrp|FeesForServicesLobbying",
        "professional_fundraising": "FeesForServicesProfFundraising",
        "investment_management": "FeesForSrvcInvstMgmntFeesGrp|FeesForServicesInvstMgmntFees",
        "other_outside_services": "FeesForServicesOtherGrp|FeesForServicesOther",
        "advertising": "AdvertisingGrp|Advertising",
        "office": "OfficeExpensesGrp|OfficeExpenses",
        "information_technology": "InformationTechnologyGrp|InformationTechnology",
        "royalties": "RoyaltiesGrp|Royalties",
        "occupancy": "OccupancyGrp|Occupancy",
        "travel": "TravelGrp|Travel",
        "conferences": "ConferencesMeetingsGrp|ConferencesMeetings",
        "interest": "InterestGrp|Interest",
        "payments_to_affiliates": "PaymentsToAffiliatesGrp|PaymentsToAffiliates",
        "depreciation": "DepreciationDepletionGrp|DepreciationDepletion",
        "insurance": "InsuranceGrp|Insurance",
    },
    "990EZ": {
        "professional_fees": "FeesAndOtherPymtToIndCntrctAmt|FeesAndOthPymtToIndContractors",
        "occupancy": "OccupancyRentUtltsAndMaintAmt|OccupancyRentUtilitiesAndMaint",
        "printing_and_postage": "PrintingPublicationsPostageAmt|PrintingPublicationsPostage",
        "other": "OtherExpensesTotalAmt|OtherExpensesTotal",
    },
    "990PF": {
        "officer_pay": "R/CompOfcrDirTrstRevAndExpnssAmt|R/CompOfcrDirTrstRevAndExpnss",
        "other_salaries": "R/OthEmplSlrsWgsRevAndExpnssAmt|R/OthEmplSlrsWgsRevAndExpnss",
        "pension_and_benefits": "R/PensionEmplBnftRevAndExpnssAmt|R/PensionEmplBnftRevAndExpnss",
        "legal": "R/LegalFeesRevAndExpnssAmt|R/LegalFeesRevAndExpnss",
        "accounting": "R/AccountingFeesRevAndExpnssAmt|R/AccountingFeesRevAndExpnss",
        "other_outside_services": "R/OtherProfFeesRevAndExpnssAmt|R/OtherProfFeesRevAndExpnss",
        "occupancy": "R/OccupancyRevAndExpnssAmt|R/OccupancyRevAndExpnss",
        "travel_and_conferences": (
            "R/TravConfMeetingRevAndExpnssAmt|R/TravConfMeetingRevAndExpnss"
        ),
        "printing": "R/PrintingAndPubRevAndExpnssAmt|R/PrintingAndPubRevAndExpnss",
        "other": "R/OtherExpensesRevAndExpnssAmt|R/OtherExpensesRevAndExpnss",
    },
    "990T": {},
}
_PAY_DETAIL = {
    "base_pay": "BaseCompensationFilingOrgAmt|BaseCompensationFilingOrg",
    "bonus": "BonusFilingOrganizationAmount|BonusFilingOrg",
    "other_pay": "OtherCompensationFilingOrgAmt|OtherCompensationFilingOrg",
    "deferred_pay": "DeferredCompensationFlngOrgAmt|DeferredCompFilingOrg",
    "nontaxable_benefits": "NontaxableBenefitsFilingOrgAmt|NontaxableBenefitsFilingOrg",
    "total_from_organization": "TotalCompensationFilingOrgAmt|TotalCompensationFilingOrg",
    "base_pay_related": "CompensationBasedOnRltdOrgsAmt|CompBasedOnRelatedOrgs",
    "bonus_related": "BonusRelatedOrganizationsAmt|BonusRelatedOrgs",
    "other_pay_related": "OtherCompensationRltdOrgsAmt|OtherCompensationRelatedOrgs",
    "deferred_pay_related": "DeferredCompRltdOrgsAmt|DeferredCompRelatedOrgs",
    "nontaxable_benefits_related": "NontaxableBenefitsRltdOrgsAmt|NontaxableBenefitsRelatedOrgs",
    "total_from_related": "TotalCompensationRltdOrgsAmt|TotalCompensationRelatedOrgs",
}
_AFFILIATES = {
    "owned_entity": "IdDisregardedEntitiesGrp|Form990ScheduleRPartI",
    "nonprofit": "IdRelatedTaxExemptOrgGrp|Form990ScheduleRPartII",
    "partnership": "IdRelatedOrgTxblPartnershipGrp|Form990ScheduleRPartIII",
    "corporation_or_trust": "IdRelatedOrgTxblCorpTrGrp|Form990ScheduleRPartIV",
    "unrelated_partnership": "UnrelatedOrgTxblPartnershipGrp|Form990ScheduleRPartVI",
}
_HOSPITAL = {
    "licensed": "LicensedHospitalInd|LicensedHospital",
    "general": "GeneralMedicalAndSurgicalInd|GeneralMedicalAndSurgical",
    "childrens": "ChildrensHospitalInd|ChildrensHospital",
    "teaching": "TeachingHospitalInd|TeachingHospital",
    "critical_access": "CriticalAccessHospitalInd|CriticalAccessHospital",
    "research": "ResearchFacilityInd|ResearchFacility",
    "emergency_24_hours": "EmergencyRoom24HrsInd|Er24Hours",
    "other_emergency": "EmergencyRoomOtherInd|ErOther",
}
# How officers write their titles: the short form, the long form and what counts as either.
_TITLES = (
    ("CEO", "CHIEF EXECUTIVE OFFICER", r"CHIEF EXEC\w*"),
    ("CFO", "CHIEF FINANCIAL OFFICER", r"CHIEF FIN\w*"),
    ("COO", "CHIEF OPERATING OFFICER", r"CHIEF OPER\w*"),
    ("CTO", "CHIEF TECHNOLOGY OFFICER", r"CHIEF TECH\w*"),
    ("CIO", "CHIEF INFORMATION INVESTMENT OFFICER", r"CHIEF (?:INFO|INVEST)\w*"),
    ("CMO", "CHIEF MARKETING MEDICAL OFFICER", r"CHIEF (?:MARKET|MED)\w*"),
    ("CHRO", "CHIEF HUMAN RESOURCES OFFICER", r"CHIEF HUMAN RES\w*"),
    ("EVP", "EXECUTIVE VICE PRESIDENT", r"EXEC\w* (?:VICE PRES\w*|VP)"),
    ("SVP", "SENIOR VICE PRESIDENT", r"(?:SR|SENIOR) (?:VICE PRES\w*|VP)"),
    ("VP", "VICE PRESIDENT", r"VICE PRES\w*"),
    ("HR", "HUMAN RESOURCES", r"HUMAN RES\w*"),
    ("IT", "INFORMATION TECHNOLOGY", r"INFORMATION TECH\w*"),
)


def _find(node: Element | None, paths: str) -> Element | None:
    """The first element found among "|"-separated paths."""
    if node is None:
        return None
    for path in paths.split("|"):
        found = node.find(path)
        if found is not None:
            return found
    return None


def _all(node: Element | None, paths: str) -> list[Element]:
    return [] if node is None else [e for path in paths.split("|") for e in node.findall(path)]


def _text(node: Element | None, paths: str) -> str | None:
    for path in paths.split("|") if node is not None else ():
        found = node.find(path) if node is not None else None
        text = " ".join((found.text or "").split()) if found is not None else ""
        if text:
            return text
    return None


def _number(node: Element | None, paths: str) -> int | float | None:
    text = _text(node, paths)
    try:
        value = float(text or "")
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def _ticked(node: Element | None, paths: str) -> bool:
    return (_text(node, paths) or "0").lower() not in ("0", "false")


def _firm(node: Element | None) -> str | None:
    if node is None:
        return None
    lines = (
        _text(node, "BusinessNameLine1Txt|BusinessNameLine1"),
        _text(node, "BusinessNameLine2Txt|BusinessNameLine2"),
    )
    return " ".join(line for line in lines if line) or None


def _who(node: Element | None) -> tuple[str | None, bool]:
    """A name and whether it is a person. Some returns put a firm in the person field."""
    firm = _firm(
        _find(
            node,
            "BusinessName|NameBusiness|OrganizationBusinessName|NameOfOrganization|"
            "PersonsWithBooksName|BooksInCareOfBusinessName",
        )
    )
    person = _text(
        node,
        "PersonNm|NamePerson|PersonName|Name|NameOfIndividual|IndividualWithBooksNm|"
        "BooksInCareOfPersonName",
    )
    if firm or person is None:
        return firm, False
    return person, not _FIRM.search(person)


def _official(node: Element) -> tuple[str | None, bool]:
    """The same for a list of officers, where nearly every row is a person."""
    name = _who(node)[0]
    return name, not _TRUSTEE_FIRM.search(name or "")


def _filled(text: str | None) -> str | None:
    return None if (text or "").upper().strip(". ") in _BLANK else text


def _address(node: Element | None) -> dict[str, JsonValue] | None:
    for place in node if node is not None else ():
        tag = place.tag
        if "Address" not in tag or len(place) == 0:
            continue
        address: dict[str, JsonValue] = {
            "street": _text(place, "AddressLine1Txt|AddressLine1"),
            "street_2": _text(place, "AddressLine2Txt|AddressLine2"),
            "city": _text(place, "CityNm|City"),
            "state": _text(place, "StateAbbreviationCd|State|ProvinceOrStateNm|ProvinceOrState"),
            "postal_code": _text(place, "ZIPCd|ZIPCode|ForeignPostalCd|PostalCode"),
            "country": _text(place, "CountryCd|Country") or "US",
        }
        if address["city"] or address["street"]:
            return address
        return _address(place)
    return None


def _one_line(address: JsonValue) -> str | None:
    if not isinstance(address, dict):
        return None
    parts = (address["street"], address["street_2"], address["city"])
    area = " ".join(str(p) for p in (address["state"], address["postal_code"]) if p)
    country = "" if address["country"] == "US" else str(address["country"])
    return ", ".join([str(p) for p in parts if p] + [p for p in (area, country) if p])


def _date(value: JsonValue) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class _Return:
    object_id: str
    url: str
    root: Element
    form_type: str
    form: Element | None
    grants: list[dict[str, JsonValue]]

    @property
    def header(self) -> Element | None:
        return self.root.find("ReturnHeader")

    @property
    def name(self) -> str:
        return _firm(_find(self.header, "Filer/BusinessName|Filer/Name")) or "Name not given"

    @property
    def tax_year(self) -> int:
        return int(_number(self.header, "TaxYr|TaxYear") or 0)

    def section(self, name: str) -> Element | None:
        return self.root.find(f"ReturnData/{name}")

    def amounts(self, table: dict[str, dict[str, str]]) -> dict[str, JsonValue]:
        form = self.form
        if form is None:
            return {}
        found: dict[str, JsonValue] = {}
        for key, paths in table[self.form_type].items():
            paths = paths.replace("R/", "AnalysisOfRevenueAndExpenses/")
            if table is _SPENDING and self.form_type == "990":
                paths = "|".join(f"{p}/TotalAmt|{p}/Total" for p in paths.split("|"))
            found[key] = _number(form, paths)
        return found

    def summary(self) -> dict[str, JsonValue]:
        """What one return says about itself and its organization."""
        header, form = self.header, self.form
        filer = _find(header, "Filer")
        website = _text(
            form,
            "WebsiteAddressTxt|WebSite|StatementsRegardingActyGrp/WebsiteAddressTxt|"
            "StatementsRegardingActivities/WebsiteAddress",
        )
        care_of = _text(filer, "InCareOfNm|InCareOfName")
        amounts = self.amounts(_FACTS)
        return {
            "object_id": self.object_id,
            "ein": _text(filer, "EIN"),
            "name": self.name,
            "also_known_as": _firm(_find(form, "DoingBusinessAsName|DoingBusinessAs")),
            "form_type": self.form_type,
            "tax_year": self.tax_year,
            "period_begin": _text(header, "TaxPeriodBeginDt|TaxPeriodBeginDate"),
            "period_end": _text(header, "TaxPeriodEndDt|TaxPeriodEndDate"),
            "return_timestamp": _text(header, "ReturnTs|Timestamp"),
            "amended": _ticked(form, "AmendedReturnInd|AmendedReturn"),
            "final_return": _ticked(form, "FinalReturnInd|FinalReturn|TerminatedReturn"),
            "first_return": _ticked(
                form, "InitialReturnInd|InitialReturn|InitialReturnFormerPubChrtyInd"
            ),
            "address": _address(filer),
            "in_care_of": care_of,
            "address_note": _HOME if care_of else None,
            "phone": _text(filer, "PhoneNum|Phone|ForeignPhoneNum"),
            **site_fields(
                website,
                self.name,
                _firm(_find(form, "DoingBusinessAsName|DoingBusinessAs")),
                add_scheme=False,
            ),
            "revenue": amounts.get("revenue"),
            "expenses": amounts.get("expenses"),
            "assets": amounts.get("assets"),
            "employees": _number(form, "TotalEmployeeCnt|TotalNbrEmployees"),
            "return_url": self.url,
        }

    def officers(self) -> list[dict[str, JsonValue]]:
        if self.form_type == "990":
            detail = self._pay_detail()
            people = [
                self._full_officer(group, detail)
                for group in _all(self.form, "Form990PartVIISectionAGrp|Form990PartVIISectionA")
            ]
        else:
            base = "OfficerDirTrstKeyEmplInfoGrp|OfcrDirTrusteesKeyEmployeeInfo"
            holder = _find(self.form, base) if self.form_type == "990PF" else self.form
            people = [
                self._short_officer(group, roles)
                for tags, roles in (
                    (
                        "OfficerDirectorTrusteeEmplGrp|OfficerDirectorTrusteeKeyEmpl|"
                        "OfficerDirTrstKeyEmplGrp|OfcrDirTrusteesOrKeyEmployee",
                        ["officer_director_trustee_or_key_employee"],
                    ),
                    (
                        "CompensationHighestPaidEmplGrp|CompensationOfHighestPaidEmpl",
                        ["highest_paid_employee"],
                    ),
                )
                for group in _all(holder, tags)
            ]
        self._check_names(people, "people")
        named = [person for person in people if str(person["name"] or "").upper() not in _BLANK]
        for number, person in enumerate(named, 1):
            person["id"] = f"{self.object_id}:person:{number}"
        return named

    def _pay_detail(self) -> dict[str, dict[str, JsonValue] | None]:
        """Schedule J splits the pay of the best paid people. It is joined on an exact name."""
        detail: dict[str, dict[str, JsonValue] | None] = {}
        for group in _all(
            self.section("IRS990ScheduleJ"), "RltdOrgOfficerTrstKeyEmplGrp|Form990ScheduleJPartII"
        ):
            name = (_who(group)[0] or "").upper()
            pay: dict[str, JsonValue] = {k: _number(group, p) for k, p in _PAY_DETAIL.items()}
            # Two people with one name cannot be told apart, so neither gets the detail.
            detail[name] = None if name in detail else pay
        return detail

    @staticmethod
    def _full_officer(
        group: Element, detail: dict[str, dict[str, JsonValue] | None]
    ) -> dict[str, JsonValue]:
        name, person = _official(group)
        boxes = {
            "officer": "OfficerInd|Officer",
            "key_employee": "KeyEmployeeInd|KeyEmployee",
            "highest_paid_employee": "HighestCompensatedEmployeeInd|HighestCompensatedEmployee",
            "director_or_trustee": (
                "IndividualTrusteeOrDirectorInd|IndividualTrusteeOrDirector|"
                "InstitutionalTrusteeInd|InstitutionalTrustee"
            ),
            "former": "FormerOfcrDirectorTrusteeInd|Former",
        }
        roles: list[JsonValue] = [role for role, paths in boxes.items() if _ticked(group, paths)]
        paid = (
            _number(group, "ReportableCompFromOrgAmt|ReportableCompFromOrganization"),
            _number(group, "ReportableCompFromRltdOrgAmt|ReportableCompFromRelatedOrgs"),
            _number(group, "OtherCompensationAmt|OtherCompensation"),
        )
        return {
            "name": name,
            "is_person": person,
            "title": _text(group, "TitleTxt|Title"),
            "roles": roles,
            "status": "former" if "former" in roles else "current",
            "hours_per_week": _number(group, "AverageHoursPerWeekRt|AverageHoursPerWeek"),
            "hours_per_week_related": _number(
                group, "AverageHoursPerWeekRltdOrgRt|AverageHoursPerWeekRelated"
            ),
            "pay_from_organization": paid[0],
            "pay_from_related_organizations": paid[1],
            "other_pay_and_benefits": paid[2],
            "expense_account": None,
            "total_pay": _total(paid),
            "pay_detail": cast(JsonValue, detail.get((name or "").upper())),
            "address": None,
            "address_note": None,
        }

    @staticmethod
    def _short_officer(group: Element, roles: list[str]) -> dict[str, JsonValue]:
        name, person = _official(group)
        paid = (
            _number(group, "CompensationAmt|Compensation"),
            _number(
                group,
                "EmployeeBenefitProgramAmt|EmployeeBenefitsAmt|ContriToEmplBenefitPlansEtc|"
                "EmployeeBenefits",
            ),
            _number(
                group,
                "ExpenseAccountOtherAllwncAmt|ExpenseAccountAmt|ExpenseAccountOtherAllowances|"
                "ExpenseAccount",
            ),
        )
        address = _address(group)
        return {
            "name": name,
            "is_person": person,
            "title": _text(group, "TitleTxt|Title"),
            "roles": cast(JsonValue, roles),
            "status": None,
            "hours_per_week": _number(
                group,
                "AverageHrsPerWkDevotedToPosRt|AverageHoursPerWeekRt|"
                "AvgHoursPerWkDevotedToPosition|AverageHoursPerWeek",
            ),
            "hours_per_week_related": None,
            "pay_from_organization": paid[0],
            "pay_from_related_organizations": None,
            "other_pay_and_benefits": paid[1],
            "expense_account": paid[2],
            "total_pay": _total(paid),
            "pay_detail": None,
            "address": cast(JsonValue, address),
            "address_note": _HOME if address and person else None,
        }

    def _check_names(self, rows: list[dict[str, JsonValue]], what: str) -> None:
        """Raise when rows have facts but not one has a name, not even NONE or N/A."""
        facts = ("title", "total_pay", "amount", "service", "ein", "activity", "purpose", "type")
        if any(row["name"] for row in rows):
            return
        if any(row.get(fact) for row in rows for fact in facts):
            raise UpstreamError(
                f"The names of the {what} on the return {self.object_id} could not be read, so "
                "this is not evidence that it lists none"
            )

    def rows(self, key: str) -> list[dict[str, JsonValue]]:
        """One of the lists, with an ID on each row and the largest amount first."""
        found: list[dict[str, JsonValue]]
        found = self.grants if key == "grants" else getattr(self, f"_{key}")()
        self._check_names(found, key)
        named = [row for row in found if _filled(cast(str | None, row["name"]))]
        kind = "facility" if key == "facilities" else key.rstrip("s")
        for number, row in enumerate(named, 1):
            row["id"] = f"{self.object_id}:{kind}:{number}"
            row["return_url"] = self.url
        return sorted(named, key=lambda row: -float(cast(float, row.get("amount") or 0)))

    def _contractors(self) -> list[dict[str, JsonValue]]:
        base = "OfficerDirTrstKeyEmplInfoGrp|OfcrDirTrusteesKeyEmployeeInfo"
        holder = _find(self.form, base) if self.form_type == "990PF" else self.form
        rows: list[dict[str, JsonValue]] = []
        for group in holder if holder is not None else ():
            service = "ServicesDesc|DescriptionOfServices|ServiceTypeTxt|TypeOfService"
            named = _find(group, "ContractorName|NameOfContractor")
            if named is None and _find(group, service) is None:
                continue
            name, person = _who(group if named is None else named)
            address = _address(group)
            rows.append(
                {
                    "name": name,
                    "is_person": person,
                    "service": _text(group, service),
                    "amount": _number(group, "CompensationAmt|Compensation"),
                    "address": cast(JsonValue, address),
                    "address_note": _HOME if address and person else None,
                }
            )
        return rows

    def _affiliates(self) -> list[dict[str, JsonValue]]:
        """Schedule R: entities the organization owns and organizations related to it."""
        schedule = self.section("IRS990ScheduleR")
        return [
            {
                "name": _firm(
                    _find(
                        group,
                        "DisregardedEntityName|RelatedOrganizationName|BusinessName|"
                        "NameOfDisregardedEntity|NameOfRelatedOrg|NameOfEntity",
                    )
                ),
                "relation": relation,
                "ein": _filled(_text(group, "EIN")),
                "activity": _filled(
                    _text(group, "PrimaryActivitiesTxt|PrimaryActivities|PrimaryActivity")
                ),
                "formed_in": _text(
                    group,
                    "LegalDomicileStateCd|LegalDomicileForeignCountryCd|LegalDomicileState|"
                    "LegalDomicileForeignCountry",
                ),
                "tax_section": _filled(_text(group, "ExemptCodeSectionTxt|ExemptCodeSection")),
                "charity_type": _filled(_text(group, "PublicCharityStatusTxt|PublicCharityStatus")),
                "entity_type": _filled(_text(group, "EntityTypeTxt|TypeOfEntity")),
                "controlled_by": _filled(_firm(_find(group, "DirectControllingEntityName"))),
                "ownership_share": _number(group, "OwnershipPct|PercentageOwnership"),
                "income": _number(
                    group, "TotalIncomeAmt|ShareOfTotalIncomeAmt|TotalIncome|ShareOfTotalIncome"
                ),
                "assets": _number(
                    group,
                    "EndOfYearAssetsAmt|ShareOfEOYAssetsAmt|EOYAssets|ShareOfEOYAssets",
                ),
                "address": cast(JsonValue, _address(group)),
            }
            for relation, tags in _AFFILIATES.items()
            for group in _all(schedule, tags)
        ]

    def _facilities(self) -> list[dict[str, JsonValue]]:
        """Schedule H: each hospital, then the clinics and other places of care."""
        schedule = self.section("IRS990ScheduleH")
        hospitals = _all(schedule, "HospitalFacilitiesGrp|Form990ScheduleHPartVSectionA")
        others = _all(
            schedule,
            "OthHlthCareFcltsNotHospitalGrp/OthHlthCareFcltsGrp|"
            "Form990ScheduleHPartVSectionC/OtherFacilities|"
            "Form990ScheduleHPartVSectionD/OtherFacilities",
        )
        return [
            {
                "name": _firm(_find(group, "BusinessName|Name")),
                "is_hospital": number < len(hospitals),
                "type": _text(group, "FacilityTxt|FacilityType|OtherDesc|Other"),
                "features": [key for key, paths in _HOSPITAL.items() if _ticked(group, paths)],
                "state_license": _filled(_text(group, "StateLicenseNum")),
                **site_fields(
                    _text(group, "WebsiteAddressTxt|WebsiteAddress"), add_scheme=False
                ),
                "address": cast(JsonValue, _address(group)),
            }
            for number, group in enumerate(hospitals + others)
        ]

    def contractor_count(self) -> int | float | None:
        return _number(
            self.form,
            "CntrctRcvdGreaterThan100KCnt|NumberOfContractorsGT100K|TotNumCntrctPdOver100KProfSer|"
            "OfficerDirTrstKeyEmplInfoGrp/ContractorPaidOver50kCnt|"
            "OfcrDirTrusteesKeyEmployeeInfo/TotNumberOfCntrctPaidOver50k",
        )

    def fundraisers(self) -> list[JsonValue]:
        rows: list[JsonValue] = []
        for group in _all(
            self.section("IRS990ScheduleG"),
            "FundraiserActivityInfoGrp|FundraiserActivityInformation",
        ):
            name, person = _who(group)
            if (name or "").upper() in _BLANK:
                continue
            address = _address(group)
            rows.append(
                {
                    "name": name,
                    "is_person": person,
                    "activity": _text(group, "ActivityTxt|Activity"),
                    "amount_raised": _number(group, "GrossReceiptsAmt|GrossReceipts"),
                    "amount_kept_by_fundraiser": _number(
                        group, "RetainedByContractorAmt|AmountRetainedByContractor"
                    ),
                    "amount_to_organization": _number(
                        group, "NetToOrganizationAmt|NetToOrganization"
                    ),
                    "address": cast(JsonValue, address),
                    "address_note": _HOME if address and person else None,
                }
            )
        return rows

    def leaders(self) -> dict[str, JsonValue]:
        signer = _find(self.header, "BusinessOfficerGrp|Officer")
        address = _address(self.form) if self.form_type == "990" else None
        return {
            "principal_officer": _text(self.form, "PrincipalOfficerNm|NameOfPrincipalOfficerPerson")
            or _firm(_find(self.form, "PrincipalOfcrBusinessName|NameOfPrincipalOfficerBusiness")),
            "principal_officer_address": cast(JsonValue, address),
            "principal_officer_address_note": _HOME if address else None,
            "signed_by": {
                "name": _text(signer, "PersonNm|Name"),
                "title": _text(signer, "PersonTitleTxt|Title"),
                "phone": _text(signer, "PhoneNum|Phone|ForeignPhoneNum"),
                "date": _text(signer, "SignatureDt|DateSigned"),
            },
        }

    def profile(self) -> dict[str, JsonValue]:
        form, header = self.form, self.header
        firm = _find(header, "PreparerFirmGrp|PreparerFirm")
        preparer = _find(header, "PreparerPersonGrp|Preparer")
        books = _find(
            form,
            "BooksInCareOfDetail|TheBooksAreInCareOf|StatementsRegardingActyGrp|"
            "StatementsRegardingActivities",
        )
        keeper, keeper_is_person = _who(books)
        keeper_address = _address(books)
        return {
            **self.summary(),
            **self.leaders(),
            "mission": _text(
                form,
                "MissionDesc|MissionDescription|PrimaryExemptPurposeTxt|PrimaryExemptPurpose|"
                "ActivityOrMissionDesc|ActivityOrMissionDescription",
            ),
            "activity_summary": _text(form, "ActivityOrMissionDesc|ActivityOrMissionDescription"),
            "programs": self._programs(),
            "tax_status": self._tax_status(),
            "year_formed": _number(form, "FormationYr|YearFormation"),
            "state_formed": _text(form, "LegalDomicileStateCd|StateLegalDomicile"),
            "volunteers": _number(form, "TotalVolunteersCnt|TotalNbrVolunteers"),
            "board_members": _number(
                form, "VotingMembersGoverningBodyCnt|NbrVotingMembersGoverningBody"
            ),
            "people_paid_over_100k": _number(
                form, "IndivRcvdGreaterThan100KCnt|NumberIndividualsGT100K"
            ),
            "finances": self.amounts(_FACTS),
            "program_revenue": self._program_revenue(),
            "spending": self.amounts(_SPENDING),
            "return_preparer": {
                "firm": _firm(_find(firm, "PreparerFirmName|PreparerFirmBusinessName")),
                "firm_ein": _text(firm, "PreparerFirmEIN|EIN"),
                "person": _text(preparer, "PreparerPersonNm|Name"),
                "phone": _text(preparer, "PhoneNum|Phone|ForeignPhoneNum"),
                "address": cast(JsonValue, _address(firm)),
            },
            "books_kept_by": {
                "name": keeper,
                "is_person": keeper_is_person if keeper else None,
                "phone": _text(books, "PhoneNum|TelephoneNumber|BooksInCareOfPhoneNumber"),
                "address": cast(JsonValue, keeper_address),
                "address_note": _HOME if keeper_address and keeper_is_person else None,
            },
            "grant_applications": self._grant_applications(),
            "affiliates_listed": len(self.rows("affiliates")),
            "facilities_listed": len(self.rows("facilities")),
        }

    def _program_revenue(self) -> list[JsonValue]:
        """What the organization charges for, line by line."""
        return [
            {
                "description": _text(group, "Desc|Description")
                or ("All other" if "Oth" in group.tag else None),
                "business_code": _text(group, "BusinessCd|BusinessCode"),
                "amount": _number(group, "TotalRevenueColumnAmt|TotalRevenueColumn"),
            }
            for group in _all(
                self.form,
                "ProgramServiceRevenueGrp|ProgramServiceRevenue|TotalOthProgramServiceRevGrp|"
                "TotalOthProgramServiceRevenue",
            )
            if len(group)
        ]

    def _grant_applications(self) -> dict[str, JsonValue] | None:
        """Whom to ask a foundation for a grant, and how."""
        parent = _find(self.form, "SupplementaryInformationGrp|SupplementaryInformation")
        if parent is None:
            return None
        contacts: list[JsonValue] = []
        for group in _all(parent, "ApplicationSubmissionInfoGrp|AppicationSubmissionInfo"):
            name = _text(group, "RecipientPersonNm|RecipientName")
            address = _address(group)
            contacts.append(
                {
                    "name": name,
                    "phone": _text(group, "RecipientPhoneNum|RecipientPhoneNumber"),
                    "email": _text(group, "RecipientEmailAddressTxt|RecipientEmailAddress"),
                    "address": cast(JsonValue, address),
                    "address_note": _HOME if address and not _FIRM.search(name or "") else None,
                    "what_to_send": _text(
                        group, "FormAndInfoAndMaterialsTxt|FormAndInfoAndMaterials"
                    ),
                    "deadlines": _text(group, "SubmissionDeadlinesTxt|SubmissionDeadlines"),
                    "limits": _text(group, "RestrictionsOnAwardsTxt|RestrictionsOnAwards"),
                }
            )
        return {
            "gives_only_to_chosen_charities": _ticked(
                parent, "OnlyContriToPreselectedInd|OnlyContributesToPreselected"
            ),
            "contacts": contacts,
        }

    def _programs(self) -> list[JsonValue]:
        rows: list[JsonValue] = []
        form = self.form
        groups = [] if form is None else [form] if self.form_type == "990" else []
        groups += _all(
            form,
            "ProgSrvcAccomActy2Grp|Activity2|ProgSrvcAccomActy3Grp|Activity3|"
            "ProgSrvcAccomActyOtherGrp|ActivityOther|ProgramSrvcAccomplishmentGrp|"
            "ProgramServiceAccomplishment",
        )
        for group in groups:
            row = {
                "description": _text(
                    group,
                    "Desc|Description|DescriptionProgramSrvcAccomTxt|"
                    "DescriptionProgramServiceAccom",
                ),
                "expenses": _number(
                    group, "ExpenseAmt|Expense|ProgramServiceExpensesAmt|ProgramServiceExpenses"
                ),
                "grants": _number(
                    group, "GrantAmt|Grants|GrantsAndAllocationsAmt|GrantsAndAllocations"
                ),
                "revenue": _number(group, "RevenueAmt|Revenue"),
            }
            if row["description"]:
                rows.append(cast(JsonValue, row))
        direct = _find(form, "SummaryOfDirectChrtblActyGrp|SummaryOfDirectCharitableActy")
        for n in range(1, 5):
            text = _text(direct, f"Description{n}Txt|Description{n}")
            if text:
                cost = _number(direct, f"Expenses{n}Amt|Expenses{n}")
                rows.append(
                    {"description": text, "expenses": cost, "grants": None, "revenue": None}
                )
        return rows

    def _tax_status(self) -> str | None:
        form = self.form
        if _ticked(form, "Organization501c3Ind|Organization501c3|Organization501c3ExemptPFInd"):
            return "501(c)(3)"
        other = _find(form, "Organization501cInd|Organization501c")
        if other is not None:
            kind = next((v for k, v in other.attrib.items() if "501c" in k), None)
            return f"501(c)({kind})" if kind else "501(c)"
        if _ticked(form, "Organization4947a1NotPFInd|Organization4947a1TrtdPFInd"):
            return "4947(a)(1)"
        if _ticked(form, "Organization527Ind|Organization527"):
            return "527"
        return "501(c)(3)" if _ticked(form, "ExemptPF") else None


def _total(paid: Iterable[int | float | None]) -> int | float | None:
    given = [amount for amount in paid if amount is not None]
    return sum(given) if given else None


def _grant(group: Element) -> dict[str, JsonValue]:
    name = _firm(_find(group, "RecipientBusinessName|RecipientNameBusiness"))
    person = None if name else _text(group, "RecipientPersonNm|RecipientPersonName")
    private = bool(person) and not _FIRM.search(person or "")
    cash = _number(group, "CashGrantAmt|AmountOfCashGrant|Amt|Amount")
    goods = _number(group, "NonCashAssistanceAmt|AmountOfNonCashAssistance")
    address = _address(group)
    return {
        "name": name or person,
        "is_person": private,
        "person_note": _PRIVATE if private else None,
        "status": _GRANTS[group.tag],
        "ein": _filled(_text(group, "RecipientEIN|EINOfRecipient")),
        "amount": _total((cash, goods)),
        "cash_amount": cash,
        "noncash_amount": goods,
        "noncash_description": _filled(
            _text(group, "NonCashAssistanceDesc|DescriptionOfNonCashAssistance")
        ),
        "noncash_valued_by": _filled(_text(group, "ValuationMethodUsedDesc|MethodOfValuation")),
        "purpose": _text(
            group,
            "PurposeOfGrantTxt|PurposeOfGrant|GrantOrContributionPurposeTxt|"
            "PurposeOfGrantOrContribution",
        ),
        "tax_section": _filled(_text(group, "IRCSectionDesc|IRCSection")),
        "charity_type": _filled(
            _text(
                group,
                "RecipientFoundationStatusTxt|RecipientFoundationStatusCd|"
                "RecipientFoundationStatus",
            )
        ),
        "relationship": _filled(_text(group, "RecipientRelationshipTxt|RecipientRelationship")),
        "address": cast(JsonValue, address),
        "address_note": _HOME if address and private else None,
    }


def _tree(
    object_id: str, content: bytes, grants: list[dict[str, JsonValue]] | None = None
) -> Element:
    """The parsed return without its longest lists. Grants go to the list given for them."""
    root = None
    try:
        for _, element in iterparse(io.BytesIO(content), events=("end",)):
            element.tag = element.tag.rpartition("}")[2]
            if element.tag in _LONG_LISTS:
                if grants is not None and element.tag in _GRANTS:
                    grants.append(_grant(element))
                element.clear()
            root = element
    except (ParseError, DefusedXmlException) as exc:
        raise UpstreamError(f"{PROVIDER} return {object_id} is cut off or not XML") from exc
    if root is None or root.tag != "Return" or root.find("ReturnHeader/Filer") is None:
        raise UpstreamError(f"{PROVIDER} return {object_id} has no filer section")
    return root


def _parse(object_id: str, url: str, content: bytes, with_grants: bool = False) -> _Return:
    grants: list[dict[str, JsonValue]] = []
    root = _tree(object_id, content, grants if with_grants else None)
    kind = (_text(root.find("ReturnHeader"), "ReturnTypeCd|ReturnType") or "").replace("-", "")
    form = root.find(f"ReturnData/IRS{kind}")
    if kind not in _FACTS or (form is None and kind != "990T"):
        raise UpstreamError(f"{PROVIDER} return {object_id} has no Form {kind or '990'} section")
    return _Return(object_id, url, root, kind, form, grants)


def _return_url(object_id: str) -> str:
    return f"{_ROOT}/EfileData/XmlFiles/{object_id}_public.xml"


def _from_index(row: _Row, match: _Match | None) -> dict[str, JsonValue]:
    """What the index says about a return whose own file could not be read."""
    return {
        **dict.fromkeys(_SUMMARY),
        "object_id": row.object_id,
        "ein": row.ein,
        "name": match and match[1],
        "form_type": row.form_type,
        "tax_year": row.tax_year,
        "period_end": row.period_end,
        "amended": row.amended,
        "return_url": _return_url(row.object_id),
    }


class NonprofitFilingsAdapter(SourceAdapter):
    provider_id = PROVIDER

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        self._grants = GrantTable(settings, http)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {
            "filings.search",
            "officers.list",
            "contractors.list",
            "grants.list",
            GRANT_SEARCH,
            "affiliates.list",
            "facilities.list",
            "organizations.get",
        }

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=PROVIDER,
            name="Nonprofit tax returns (Form 990)",
            description=(
                "Officers and their pay, top outside vendors, grants made, sites, spending and "
                "contacts from the tax returns US nonprofits file online. IRS files "
                "hosted by GivingTuesday."
            ),
            homepage="https://990data.givingtuesday.org/",
            license=(
                "Public IRS records. No separate license for GivingTuesday's copy was confirmed."
            ),
            attribution="Internal Revenue Service, copy published by GivingTuesday",
            capabilities=(
                CapabilityDescriptor(
                    id="filings.search",
                    summary=(
                        "Find a nonprofit's Form 990 tax returns by EIN, or find the EIN from the "
                        "nonprofit's name."
                    ),
                    input_model=FilingSearch,
                ),
                CapabilityDescriptor(
                    id="officers.list",
                    summary=(
                        "See who runs a nonprofit and what it pays its executives, board members "
                        "and highest paid employees, from its Form 990."
                    ),
                    input_model=OfficerList,
                ),
                CapabilityDescriptor(
                    id="contractors.list",
                    summary=(
                        "See which outside vendors a nonprofit pays most, with the service and "
                        "amount, from its Form 990."
                    ),
                    input_model=ContractorList,
                ),
                CapabilityDescriptor(
                    id="grants.list",
                    summary=(
                        "See which organizations a foundation or nonprofit gives grants to, with "
                        "the amount, purpose and address, from its Form 990."
                    ),
                    input_model=GrantList,
                ),
                GrantTable.descriptor,
                CapabilityDescriptor(
                    id="affiliates.list",
                    summary=(
                        "See the companies, partnerships and nonprofits a nonprofit owns or is "
                        "related to, with address and EIN, from its Form 990."
                    ),
                    input_model=AffiliateList,
                ),
                CapabilityDescriptor(
                    id="facilities.list",
                    summary=(
                        "See the hospitals, clinics and other sites a nonprofit health system "
                        "runs, with address and type, from its Form 990."
                    ),
                    input_model=FacilityList,
                ),
                CapabilityDescriptor(
                    id="organizations.get",
                    summary=(
                        "Get a nonprofit's phone, website, mission, employee count, revenue, "
                        "assets, spending by type and grant contact from its Form 990."
                    ),
                    input_model=OrganizationGet,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "filings.search":
            return await self._search(cast(FilingSearch, options))
        if capability_id == GRANT_SEARCH:
            return await self._grants.search(cast(GrantSearch, options))
        key = capability_id.partition(".")[0]
        found = await self._choose(cast(_Which, options), key == "grants")
        if isinstance(found, str):
            data: dict[str, JsonValue] = {key: [], "count": 0, "total": 0, "note": found}
            return AdapterResult(data=data, source_urls=[f"{_ROOT}/"], page=Page(total=0))
        chosen, filing = found
        if capability_id == "officers.list":
            return self._officers(cast(OfficerList, options), chosen, filing)
        if capability_id == "organizations.get":
            return self._organization(chosen, filing)
        return self._rows(key, cast(_RowList, options), chosen, filing)

    async def _index(self) -> _Index:
        async def build() -> _Index:
            result = await self._http.get(
                f"{_ROOT}/",
                params={"list-type": "2", "prefix": _INDEX_PREFIX},
                allowed_hosts=ALLOWED_HOSTS,
            )
            ensure_success(result, provider=PROVIDER)
            try:
                listing = fromstring(result.content)
            except (ParseError, DefusedXmlException) as exc:
                raise UpstreamError(f"{PROVIDER} sent a file list that is not XML") from exc
            for element in listing.iter():
                element.tag = element.tag.rpartition("}")[2]
            if _text(listing, "IsTruncated") == "true":
                raise UpstreamError(f"{PROVIDER} sent only part of its file list")
            files = []
            for item in listing.findall("Contents"):
                key = _text(item, "Key") or ""
                dated = re.fullmatch(_INDEX_PREFIX + r"(\d{4}-\d\d-\d\d)\.parquet", key)
                if dated:
                    files.append((dated[1], key, int(_number(item, "Size") or 0)))
            if not files:
                raise UpstreamError(f"{PROVIDER} no longer lists a Parquet index")
            date, key, size = max(files)
            return await _Index(self._http, self._settings, key, size, date).open()

        index = await self._memory.remember("index", build)
        if index.replaced:
            self._memory = Memory()
            index = await self._memory.remember("index", build)
        return index

    async def _state(self, row: _Row) -> str | None:
        """The state in the filer's address. Only the start of the return is read."""
        url = _return_url(row.object_id)
        result = await self._http.get(
            url,
            allowed_hosts=ALLOWED_HOSTS,
            headers={"Range": f"bytes=0-{_HEAD_BYTES - 1}", "Accept-Encoding": "identity"},
        )
        ensure_success(result, provider=PROVIDER)
        head, end, _ = result.content.partition(b"</Filer>")
        if not end:
            address = (await self._load(row.object_id)).summary()["address"]
        else:
            tree = _tree(row.object_id, head + end + b"</ReturnHeader></Return>")
            address = cast(JsonValue, _address(tree.find("ReturnHeader/Filer")))
        return cast(str | None, address["state"]) if isinstance(address, dict) else None

    async def _load(self, object_id: str, listed: bool = True, grants: bool = False) -> _Return:
        url = _return_url(object_id)
        try:
            file = await read_file(
                self._http,
                self._settings,
                provider=PROVIDER,
                url=url,
                allowed_hosts=ALLOWED_HOSTS,
                max_bytes=_MAX_RETURN_BYTES,
                timeout_seconds=_TIMEOUT_SECONDS,
            )
        except UpstreamRejected as exc:
            if exc.upstream_status in (403, 404) and listed:
                raise UpstreamError(
                    f"{PROVIDER} lists return {object_id} but does not hold its file"
                ) from exc
            if exc.upstream_status in (403, 404):
                raise ResourceNotFound(
                    f"There is no return {object_id} in this copy of the IRS files",
                    upstream_status=exc.upstream_status,
                ) from exc
            raise
        return await asyncio.to_thread(_parse, object_id, url, file.content, grants)

    async def _choose(
        self, options: _Which, grants: bool
    ) -> tuple[dict[str, JsonValue], _Return] | str:
        """Pick one return and say why it was picked, or say why there is none."""
        if options.object_id:
            try:
                filing = await self._load(options.object_id, False, grants)
            except ResourceNotFound as exc:
                return f"{exc}. Find the right number with filings.search."
            if filing.form is None or filing.form_type == "990T":
                return (
                    f"Return {options.object_id} is a Form 990-T, which lists no officers, "
                    "vendors or mission. Pick another return with filings.search."
                )
            return {
                "return_used": "The return you asked for.",
                "index_date": None,
                "other_returns_for_period": None,
            }, filing
        index, ein = await self._index(), cast(str, options.ein)
        rows = await index.returns(ein, options.tax_year)
        usable = [row for row in rows if row.form_type != "990T"]
        if not usable and not options.tax_year:
            rows = await index.returns(ein, every=True)
            usable = [row for row in rows if row.form_type != "990T"]
        if not usable:
            when = f" for tax year {options.tax_year}" if options.tax_year else ""
            return (
                f"No Form 990 for EIN {ein}{when} in the index dated {index.date}. Churches, "
                "very small groups that file a postcard, and paper filers are not in it. "
                "Check the EIN with filings.search."
            )
        row = usable[0]
        same = [r for r in usable[1:] if r.period_end == row.period_end]
        used = f"The newest return in the index for the period that ended {row.period_end}."
        if options.tax_year:
            used = f"The return for tax year {options.tax_year}, period ended {row.period_end}."
        if same:
            used += f" {len(same) + 1} returns cover this period. "
            used += (
                "Two arrived on the same day, so the amended one is used."
                if row.received == same[0].received and row.amended > same[0].amended
                else "The last one received is used."
            )
        return {
            "return_used": used,
            "index_date": index.date,
            "other_returns_for_period": [
                {
                    "object_id": r.object_id,
                    "form_type": r.form_type,
                    "amended": r.amended,
                    "return_url": _return_url(r.object_id),
                }
                for r in same
            ],
        }, await self._load(row.object_id, grants=grants)

    # filings.search

    async def _search(self, options: FilingSearch) -> AdapterResult:
        index = await self._index()
        page = slice(options.offset, options.offset + options.limit)
        if options.ein:
            rows, note = await self._by_ein(index, options)
            asked: dict[str, JsonValue] = {"ein": options.ein}
            total, shown = len(rows), rows[page]
            matches: list[_Match | None] = [None] * len(shown)
            unchecked = 0
        else:
            ranked, note, asked, unchecked = await self._by_name(index, options)
            total, matches = len(ranked), [found for _, found in ranked[page]]
            shown = await asyncio.gather(
                *(self._newest(index, ein, options) for ein, _ in ranked[page])
            )
        filings = await asyncio.gather(*(if_read(self._load(row.object_id)) for row in shown))
        if unread := filings.count(None):
            note += (
                f" {unread} of these returns could not be opened just now, so only the facts of "
                "the index are given for them."
            )
        listed: list[dict[str, JsonValue]] = [
            {
                **(filing.summary() if filing else _from_index(row, match)),
                "match": match and match[0],
                "matched_name": match and match[1],
                "matched_tax_year": match and match[2],
            }
            for row, filing, match in zip(shown, filings, matches, strict=True)
        ]
        if total and not listed:
            note = f"There are {total} rows and offset {options.offset} is past the last one."
        end = options.offset + len(listed)
        return AdapterResult(
            data={
                "filings": cast(JsonValue, listed),
                "count": len(listed),
                "total": total,
                "matches_not_checked": unchecked,
                "searched_as": cast(JsonValue, asked),
                "index_date": index.date,
                "note": note,
            },
            source_urls=[index.url, *(str(item["return_url"]) for item in listed)],
            page=Page(total=total, next_cursor=str(end) if listed and end < total else None),
            primitives=[self._filing_primitive(item) for item in listed],
        )

    @staticmethod
    def _fits(options: FilingSearch, form_type: str) -> bool:
        return form_type == options.form_type if options.form_type else form_type != "990T"

    async def _newest(self, index: _Index, ein: str, options: FilingSearch) -> _Row:
        rows = await index.returns(ein, options.tax_year)
        fitting = [row for row in rows if self._fits(options, row.form_type)]
        if not fitting:
            rows = await index.returns(ein, every=True)
            fitting = [row for row in rows if self._fits(options, row.form_type)]
        return fitting[0]

    async def _by_ein(self, index: _Index, options: FilingSearch) -> tuple[list[_Row], str]:
        ein = cast(str, options.ein)
        first = options.tax_year or index.floor
        if options.tax_year or options.all_years:
            rows = await index.returns(ein, options.tax_year, every=options.all_years)
            note = "Lists the returns this copy of the IRS files holds. Some are missing."
        else:
            rows = await index.returns(ein)
            note = (
                f"Covers tax years {first} on. Set all_years to true for older returns. This copy "
                "of the IRS files does not hold every return."
            )
            if not rows:
                rows = await index.returns(ein, every=True)
                note = f"There is no return since tax year {first}, so all years were read."
        if options.form_type:
            rows = [row for row in rows if row.form_type == options.form_type]
        if not rows:
            note = (
                f"No return matches EIN {ein} and these filters. Churches, very small groups that "
                "file a postcard, and paper filers are not in this index. Check the number too."
            )
        return rows, note

    async def _by_name(
        self, index: _Index, options: FilingSearch
    ) -> tuple[list[tuple[str, _Match]], str, dict[str, JsonValue], int]:
        """EINs in the order to show them, with how and on what name each one matched."""
        name, state = cast(str, options.name), options.state and options.state.upper()
        # People write Code.org as Code org.
        name = re.sub(r"(?i)^(\w+) org$", r"\1.org", name)
        site = _WEB.fullmatch(name)
        if site:
            domain = site[1].lower()
            rows, unchecked = await self._rank(index, options, "", domain, state)
            if rows:
                note = (
                    "The website can come from an older return, see matched_tax_year. The index "
                    "has few websites for tax year 2024, so a newer one can be missing."
                )
                asked: dict[str, JsonValue] = {"website": domain, "state": state}
                return rows, self._row_note(options, unchecked) + " " + note, asked, unchecked
        hint = None if state else _split_state(name)
        if hint and hint[2]:
            name, state = hint[0], hint[1]
        rows, unchecked = await self._rank(index, options, name, None, state)
        extra = ""
        if not rows and hint and not hint[2]:
            name, state = hint[0], hint[1]
            rows, unchecked = await self._rank(index, options, name, None, state)
        elif hint and not hint[2]:
            extra = f" For every match in one state, set state to {hint[1]}."
        asked = {"name": name, "state": state}
        if rows:
            if not options.tax_year and not options.all_years:
                extra += (
                    f" Covers returns for tax year {index.floor} on. Set all_years to true to add "
                    "organizations that stopped filing before that."
                )
            return rows, self._row_note(options, unchecked) + extra, asked, unchecked
        if not _words(name):
            return [], f"{name!r} holds only common words. Add another word of the name.", asked, 0
        years = f"tax year {options.tax_year or f'{index.floor} or later'}"
        note = (
            f"No organization matches every word of {name!r}"
            + (f" in {state}" if state else "")
            + (" on any return. " if options.all_years else f" on a return for {years}. ")
            + ("No return lists it as a website either. " if site else "")
            + "Try fewer words or the full legal name. "
            + ("If these are initials, spell them out. " if re.fullmatch(r"\w{2,5}", name) else "")
        )
        if not options.tax_year and not options.all_years:
            note += "Set all_years to true to search older returns too. "
        if options.tax_year == 2013:
            note += "The index has no names for tax year 2013. "
        note += "Churches, very small groups and paper filers are not in this index."
        return rows, note + self._unchecked_note(unchecked), asked, unchecked

    @classmethod
    def _row_note(cls, options: FilingSearch, unchecked: int) -> str:
        each = f"the return for tax year {options.tax_year}" if options.tax_year else "the newest"
        return (
            f"Each row is {each}{'' if options.tax_year else ' return'} of one organization. "
            "Similar names can be separate organizations, so check the address."
            + cls._unchecked_note(unchecked)
        )

    @staticmethod
    def _unchecked_note(unchecked: int) -> str:
        if not unchecked:
            return ""
        return (
            f" This list is not complete. {unchecked} more organizations match the name but have "
            "another state in the index or, on short forms, none. Their addresses were not checked."
        )

    async def _rank(
        self,
        index: _Index,
        options: FilingSearch,
        name: str,
        domain: str | None,
        state: str | None,
    ) -> tuple[list[tuple[str, _Match]], int]:
        """One entry for each organization, by how close the name is and how large it is."""
        year, words = options.tax_year, _words(name)
        if not words and not domain:
            return [], 0
        # Newer rows seldom hold a website, so a website is looked up in every year.
        every = options.all_years or (domain is not None and not year)
        recent = not every and (not year or year >= index.floor)
        parts = index.recent if recent else index.parts
        if year:
            parts = [part for part in parts if part.first_year <= year <= part.last_year]

        async def search(part: _Part) -> list[tuple[str, int, int, str, str, float, str]]:
            text = await index.lines(part, "Website" if domain else "OrganizationName", recent)
            if domain:
                lines = await asyncio.to_thread(_match_sites, text, domain)
            else:
                lines = await asyncio.to_thread(_match_lines, text, words)
            if not lines:
                return []
            years = await index.values(part, "TaxYear", list(lines))
            forms = await index.values(part, "FormType", list(lines))
            kept = [
                n
                for n in lines
                if self._fits(options, forms[n])
                and (years[n] == str(year) if year else every or int(years[n] or 0) >= index.floor)
            ]
            ends, sizes, formed = await asyncio.gather(
                *(
                    index.values(part, column, kept)
                    for column in ("TaxPeriodEndDate", "TotalRevenueCY", "LegalDomicileState")
                )
            )
            if every or (year and year < 2013):
                # The index has no revenue for these years, so assets show the size.
                blank = [n for n in kept if not sizes[n]]
                sizes |= await index.values(part, "TotalAssetsBkEOY", blank)
            if domain:
                eins = await index.values(part, "EIN", kept)
            else:
                column = await index.lines(part, "EIN", recent)
                eins = {n: column[n * 10 : n * 10 + 9].decode() for n in kept}
            return [
                (
                    eins[n],
                    len(_MATCHES) - 1 if domain else _closeness(name, lines[n]),
                    -int(years[n] or 0),
                    " ".join(lines[n].decode("utf-8", "replace").split()),
                    ends[n],
                    float(sizes[n] or 0),
                    formed[n],
                )
                for n in kept
            ]

        # The closest name of an organization, and the size and state on its newest return.
        best: dict[str, tuple[tuple[int, int, str], tuple[str, float, str]]] = {}
        turn = asyncio.Semaphore(4 if recent else 2)

        async def in_turn(part: _Part) -> list[tuple[str, int, int, str, str, float, str]]:
            async with turn:
                return await search(part)

        for found in await asyncio.gather(*map(in_turn, parts)):
            for ein, level, when, line, *rest in found:
                closest, newest = (level, when, line), cast(tuple[str, float, str], tuple(rest))
                if ein in best:
                    closest, newest = min(closest, best[ein][0]), max(newest, best[ein][1])
                best[ein] = closest, newest
        ranked = sorted(
            best, key=lambda ein: (_score(best[ein][0][0], best[ein][1][1]), best[ein][0][0], ein)
        )
        unchecked = 0
        if state:
            inside = {ein for ein in ranked if best[ein][1][2] == state}
            others = [ein for ein in ranked if ein not in inside]
            # With many candidates only the first are worth a read.
            checked = others[:_ADDRESS_CHECKS]
            rows = await asyncio.gather(*(self._newest(index, ein, options) for ein in checked))
            states = await asyncio.gather(
                *(self._state(row) for row in rows), return_exceptions=True
            )
            unchecked = len(others) - len(checked)
            for ein, held in zip(checked, states, strict=True):
                if isinstance(held, UpstreamError):
                    note_unread(errors=[held])
                    unchecked += 1
                elif isinstance(held, BaseException):
                    raise held
                elif held == state:
                    inside.add(ein)
            ranked = [ein for ein in ranked if ein in inside]
        return [
            (ein, (_MATCHES[level], line, -when))
            for ein in ranked
            for level, when, line in [best[ein][0]]
        ], unchecked

    # Answers from one return

    @staticmethod
    def _about(chosen: dict[str, JsonValue], filing: _Return) -> dict[str, JsonValue]:
        keys = ("ein", "name", "form_type", "tax_year", "period_begin", "period_end")
        summary = filing.summary()
        return {
            **{key: summary[key] for key in (*keys, "object_id", "amended", "return_url")},
            **chosen,
        }

    def _officers(
        self, options: OfficerList, chosen: dict[str, JsonValue], filing: _Return
    ) -> AdapterResult:
        everyone = filing.officers()
        both = "officer_director_trustee_or_key_employee"
        people = [
            person
            for person in everyone
            if _has(options.query, person["name"], person["title"])
            and (options.min_pay is None or _pay(person) >= options.min_pay)
            and (
                options.role is None
                or options.role in cast(list[str], person["roles"])
                or (
                    both in cast(list[str], person["roles"])
                    and options.role in ("officer", "key_employee", "director_or_trustee")
                )
            )
        ]
        order = ("officer", both, "key_employee", "highest_paid_employee", "director_or_trustee")

        def rank(person: dict[str, JsonValue]) -> tuple[int, float]:
            roles = cast(list[str], person["roles"])
            if options.sort == "pay":
                return 0, -_pay(person)
            if "former" in roles:
                return len(order) + 1, -_pay(person)
            place = next((n for n, role in enumerate(order) if role in roles), len(order))
            return place, -_pay(person)

        if options.sort != "as_filed":
            people.sort(key=rank)
        note = (
            "Pay is what the organization reported to the IRS. total_pay adds the reported "
            "amounts. A person listed may have left since the period ended."
        )
        if not everyone:
            note = "This return lists no officers, directors or employees by name."
        elif not people:
            note = f"None of the {len(everyone)} people on this return match these filters."
        shown = people[options.offset : options.offset + options.limit]
        about = self._about(chosen, filing)
        primitives: list[Primitive] = []
        for person in shown:
            person["return_url"] = filing.url
            attributes = {k: v for k, v in person.items() if k not in ("id", "name", "return_url")}
            attributes |= {"tax_period_end": about["period_end"]}
            title = str(person["title"] or "") or None
            name = str(person["name"])
            common: dict[str, Any] = {
                "id": str(person["id"]),
                "provider": PROVIDER,
                "title": name,
                "summary": ", ".join(p for p in (title, filing.name) if p),
                "url": filing.url,
                "identifiers": _ids(filing),
                "attributes": attributes,
            }
            primitives.append(
                Person(
                    **common, name=name, roles=[title] if title else [], affiliations=[filing.name]
                )
                if person["is_person"]
                else Organization(**common, name=name)
            )
        return self._listed(
            {**about, **filing.leaders()},
            "officers",
            shown,
            len(people),
            options.offset,
            note,
            primitives,
        )

    def _rows(
        self, key: str, options: _RowList, chosen: dict[str, JsonValue], filing: _Return
    ) -> AdapterResult:
        everyone = filing.rows(key)
        words = ("name", "service", "purpose", "activity", "type", "ein")
        rows = [
            row
            for row in everyone
            if _has(
                options.query,
                *(row.get(word) for word in words),
                None if key == "contractors" else _one_line(row["address"]),
            )
        ]
        note, extra = getattr(self, f"_about_{key}")(filing, bool(everyone))
        if everyone and not rows:
            noun = "vendors" if key == "contractors" else key
            note = f"None of the {len(everyone)} {noun} on this return match the query."
        shown = rows[options.offset : options.offset + options.limit]
        about = self._about(chosen, filing)
        return self._listed(
            {**about, **extra},
            key,
            shown,
            len(rows),
            options.offset,
            note,
            [self._row_primitive(key, row, filing, about["period_end"]) for row in shown],
        )

    @staticmethod
    def _about_contractors(filing: _Return, some: bool) -> tuple[str, dict[str, JsonValue]]:
        floor = "$50,000" if filing.form_type == "990PF" else "$100,000"
        paid = filing.contractor_count()
        note = (
            f"The form asks only for the five highest paid independent contractors over {floor}, "
            "so smaller vendors are missing. Some filers list more or fewer."
        )
        if not some:
            note = f"This return names no contractor paid over {floor}. " + (
                f"It reports {paid} of them without names."
                if paid
                else "Smaller vendors are not reported."
            )
        return note, {
            "contractors_paid_over_threshold": paid,
            "threshold": floor,
            "professional_fundraisers": filing.fundraisers(),
        }

    @staticmethod
    def _about_grants(filing: _Return, some: bool) -> tuple[str, dict[str, JsonValue]]:
        paid = filing.amounts(_FACTS).get("grants_paid")
        note = (
            "A foundation lists the grants it paid and those it approved for later years. Some "
            "write that a list is attached, and that list is not in the data."
            if filing.form_type == "990PF"
            else "The form names organizations in the United States that got more than $5,000. "
            "Grants to people and grants abroad are reported without names."
        )
        if not some:
            note = "This return names nobody who got a grant. " + (
                f"It reports ${paid:,} of grants paid without names."
                if isinstance(paid, int | float) and paid
                else "It reports no grants paid."
            )
        totals = {
            f"total_listed_{status}": sum(
                cast(float, row["amount"] or 0) for row in filing.grants if row["status"] == status
            )
            for status in ("paid", "approved_for_later")
        }
        return note, {"grants_paid": paid, **totals}

    @staticmethod
    def _about_affiliates(filing: _Return, some: bool) -> tuple[str, dict[str, JsonValue]]:
        note = (
            "From Schedule R. An owned_entity is wholly owned. An ownership_share of 1 means all "
            "of it. Income and assets are the share that belongs to this organization."
        )
        if not some:
            note = "This return lists no related organizations. Only the full Form 990 asks."
        return note, {}

    @staticmethod
    def _about_facilities(filing: _Return, some: bool) -> tuple[str, dict[str, JsonValue]]:
        note = "From Schedule H, which only organizations that run a licensed hospital file."
        if not some:
            note = "This return lists no hospitals or clinics. Only hospital organizations do."
        return note, {}

    @staticmethod
    def _row_primitive(
        key: str, row: dict[str, JsonValue], filing: _Return, period_end: JsonValue
    ) -> Primitive:
        name, place = str(row["name"]), _one_line(row["address"])
        attributes = {k: v for k, v in row.items() if k not in ("id", "name", "return_url")}
        identifiers = _ids(filing)
        if row.get("ein"):
            identifiers["ein"] = str(row["ein"])
        common: dict[str, Any] = {
            "id": str(row["id"]),
            "provider": PROVIDER,
            "title": name,
            "url": filing.url,
            "identifiers": identifiers,
            "attributes": {**attributes, "reported_by": filing.name, "tax_period_end": period_end},
        }
        if key == "grants":
            return Award(
                **common,
                summary=f"{row['purpose'] or 'Grant'}, from {filing.name}",
                recipient_name=name,
                recipient_location=place,
                amount=cast(float | None, row["amount"]),
                currency="USD",
                awarding_agency=filing.name,
            )
        if key == "facilities":
            kind = "hospital" if row["is_hospital"] else "clinic or other site"
            return Place(
                **common, summary=f"Run by {filing.name}", name=name, address=place, place_type=kind
            )
        if key == "affiliates":
            summary = f"{str(row['relation']).replace('_', ' ')} of {filing.name}"
        else:
            summary = f"{row['service'] or 'Service not given'} for {filing.name}"
        if row.get("is_person"):
            return Person(**common, summary=summary, name=name)
        return Organization(**common, summary=summary, name=name, location=place)

    def _organization(self, chosen: dict[str, JsonValue], filing: _Return) -> AdapterResult:
        profile = filing.profile()
        note = (
            "Facts come from one tax return and describe its tax period. Employees counts everyone "
            "who got a W-2 in the calendar year, so it runs above the headcount on any one day."
        )
        if filing.form_type != "990":
            note = (
                "Facts come from one tax return and describe its tax period. This short form or "
                "foundation form does not ask for employees or volunteers."
            )
        kept = ("amended", "form_type", "tax_year", "period_end", "phone", "revenue", "expenses")
        more = ("assets", "employees", "volunteers", "tax_status", "principal_officer")
        place = _one_line(profile["address"])
        return AdapterResult(
            data={
                "organizations": [{**profile, **chosen}],
                "count": 1,
                "total": 1,
                "note": note,
            },
            source_urls=[filing.url],
            page=Page(total=1),
            primitives=[
                Organization(
                    id=f"{PROVIDER}:{profile['ein']}:{filing.object_id}",
                    provider=PROVIDER,
                    title=filing.name,
                    name=filing.name,
                    legal_name=filing.name,
                    description=cast(str | None, profile["mission"]),
                    website=cast(str | None, profile["website"]),
                    headquarters=place,
                    location=place,
                    url=filing.url,
                    identifiers=_ids(filing),
                    attributes={key: profile[key] for key in (*kept, *more)}
                    | {k: profile[k] for k in ("web_page", "website_text") if profile[k]},
                )
            ],
        )

    @staticmethod
    def _listed(
        about: dict[str, JsonValue],
        key: str,
        shown: list[dict[str, JsonValue]],
        total: int,
        offset: int,
        note: str,
        primitives: list[Primitive],
    ) -> AdapterResult:
        end = offset + len(shown)
        if total and not shown:
            note = f"There are {total} rows and offset {offset} is past the last one."
        return AdapterResult(
            data={
                key: cast(JsonValue, shown),
                "count": len(shown),
                "total": total,
                "filing": about,
                "note": note,
            },
            source_urls=[str(about["return_url"])],
            page=Page(total=total, next_cursor=str(end) if shown and end < total else None),
            primitives=primitives,
        )

    @staticmethod
    def _filing_primitive(item: dict[str, JsonValue]) -> Filing:
        url, object_id = str(item["return_url"]), str(item["object_id"])
        name = str(item["name"] or f"EIN {item['ein']}")
        kept = ("tax_year", "period_begin", "amended", "address", "phone", "website")
        more = ("revenue", "expenses", "assets", "employees", "match")
        return Filing(
            id=f"{PROVIDER}:{object_id}",
            provider=PROVIDER,
            title=f"{name}, Form {item['form_type']}, period ended {item['period_end']}",
            url=url,
            identifiers={"ein": str(item["ein"]), "object_id": object_id},
            entity_name=name,
            form_type=str(item["form_type"]),
            filed_at=_date(item["return_timestamp"]),
            period_end=_date(item["period_end"]),
            accession_number=object_id,
            documents=[Link(url=url, media_type="application/xml")],
            attributes={key: item[key] for key in (*kept, *more)}
            | {k: item[k] for k in ("web_page", "website_text") if item[k]},
        )


def _ids(filing: _Return) -> dict[str, str]:
    return {
        "organization_ein": _text(filing.header, "Filer/EIN") or "",
        "object_id": filing.object_id,
    }


def _pay(person: dict[str, JsonValue]) -> float:
    return float(cast(float, person["total_pay"] or 0))


def _has(query: str | None, *values: JsonValue) -> bool:
    """Whether every word of the query begins a word of the values. CFO finds the long title."""
    if query is None:
        return True
    text = " ".join(_plain(" ".join(str(value or "") for value in values)).split())
    for short, full, pattern in _TITLES:
        if re.search(rf"\b(?:{short}|{pattern})\b", text):
            text += f" {short} {full}"
    titles = {short for short, *_ in _TITLES}
    words = _plain(query).split()
    return bool(words) and all(
        re.search(rf"\b{re.escape(word)}" + (r"\b" if word in titles else ""), text)
        for word in words
    )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [NonprofitFilingsAdapter(settings, http)]
