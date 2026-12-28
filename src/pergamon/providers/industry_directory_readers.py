"""Readers for industry directories: open tables, CSV, Excel and PDF files, and web pages.

Each reader has one job. It turns an entry, a question and a position into rows, the next position
and the publisher's own count. A question arrives as named parts, such as place and industry. A
reader sends the parts its publisher can filter by and names the rest, which the provider checks
row by row.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import html
import io
import json
import logging
import math
import re
import struct
import time
import unicodedata
import warnings
import zipfile
import zlib
from abc import ABC, abstractmethod
from bisect import bisect_right
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext, suppress
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from functools import lru_cache
from itertools import groupby, islice, pairwise, product, takewhile
from typing import Any, Literal, TypeVar, cast
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from bs4 import BeautifulSoup, Tag, XMLParsedAsHTMLWarning
from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeXml
from openpyxl import load_workbook  # type: ignore[import-untyped]
from pydantic import JsonValue
from pypdf import PdfReader
from pypdf._codecs import adobe_glyphs
from pypdf.errors import PyPdfError
from pypdf.generic import ContentStream
from pypdf.generic._font import Font

from pergamon.config import Settings
from pergamon.errors import (
    InvalidOptions,
    UnsafeUpstreamURL,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import (
    HttpGateway,
    HttpResult,
    ensure_success,
    note_held,
    note_unread,
    replaceable,
)
from pergamon.providers.bulk_files import Memory, read_file
from pergamon.providers.industry_directory_entries import (
    LETTERS,
    ROWS_OF_COMPANY,
    TABLE_READERS,
    Column,
    Directory,
    FileRequest,
    Industry,
    PdfCards,
    PdfTable,
    Place,
    SiteFilter,
    TextRows,
    country_name,
    fold_county,
    moving_words,
    plain_letters,
    region_name,
    same_name,
    spellings,
    town_spellings,
    without_accents,
    zip_starts,
)
from pergamon.providers.table_query import (
    SODA3_TIMEOUT_SECONDS,
    Filter,
    _pg_identifier,
    _pg_literal,
    _soql_column,
    _soql_literal,
    ckan_exact,
    ckan_where,
    odsql_order,
    odsql_select,
    odsql_where,
    row_matches,
    soda3_body,
    soql_order,
    soql_select,
    soql_where,
)

# A few lists are small XML files, and the page reader takes them as they are.
warnings.filterwarnings("ignore", category=XMLParsedAsHTMLWarning)

T = TypeVar("T")
Row = dict[str, JsonValue]
# Where to go on. Each reader has its own form, and only that reader reads it.
Token = list[JsonValue]
# Socrata keeps the time of the last write of every row under this name.
ROW_UPDATED = ":updated_at"

# Ordinary web pages are read one at a time on a host, with this pause between them.
PAGE_SECONDS = 2.0
_PAGE_MEMORY_SECONDS = 1800.0
_MOST_PAGE_BYTES = 32_000_000
_MOST_ROWS_KEPT = 20_000
_MOST_QUESTIONS_KEPT = 20
# Together, as text without the columns that nobody uses. The newest file always stays.
_MOST_FILE_BYTES = 64_000_000
_LARGE_FILE = 5_000_000
_MOST_BOX_PAGES = 5
_BOX_FILES = "public.boxcloud.com"
_MOST_UNPACKED_BYTES = 400_000_000
_MOST_VALUES = 100
_MAKE_FILE_SECONDS = 90.0
_TOKEN_HELP = "https://dev.socrata.com/docs/app-tokens"


# ----------------------------------------------------------------------- conditions


@dataclass(frozen=True)
class NotEnded:
    """The day in this column is today or later. With ``begins`` it is today or earlier."""

    column: str
    format: str | None
    today: date
    begins: bool = False


@dataclass(frozen=True)
class Text:
    """Text that fits one of the values. Capitals, accents, dots and hyphens do not matter."""

    column: str
    values: tuple[str, ...]
    how: Literal["same", "starts", "holds", "ends"]


@dataclass(frozen=True)
class Differs:
    """Two columns that do not hold the same text."""

    column: str
    other: str


@dataclass(frozen=True)
class AllOf:
    parts: tuple[Node, ...]


@dataclass(frozen=True)
class AnyOf:
    parts: tuple[Node, ...]


@dataclass(frozen=True)
class Not:
    part: Node


Leaf = Filter | NotEnded | Text | Differs
Node = Leaf | AllOf | AnyOf | Not


def compiled(node: Node, leaf: Callable[[Leaf], str], words: tuple[str, str]) -> str:
    """One condition in the publisher's language. ``words`` are its AND and OR."""
    if isinstance(node, Not):
        return f"(NOT {compiled(node.part, leaf, words)})"
    if isinstance(node, (AllOf, AnyOf)):
        joined = words[0] if isinstance(node, AllOf) else words[1]
        return "(" + joined.join(compiled(part, leaf, words) for part in node.parts) + ")"
    return leaf(node)


def holds(node: Node, row: Mapping[str, JsonValue], *, loose: bool = False) -> bool:
    """The same condition for a row that is already here.

    ``loose`` reads exact values as many databases do: capitals, blanks at the end and the
    difference between an empty text and nothing do not count.
    """
    if isinstance(node, AllOf):
        return all(holds(part, row, loose=loose) for part in node.parts)
    if isinstance(node, AnyOf):
        return any(holds(part, row, loose=loose) for part in node.parts)
    if isinstance(node, Not):
        return not holds(node.part, row, loose=loose)
    cell = row.get(node.column)
    if isinstance(cell, list) and cell and not _is_about_blanks(node):
        # A company with several categories, or on several rows, fits when one of them does.
        fits = (holds(node, {**row, node.column: item}, loose=loose) for item in cell)
        return all(fits) if isinstance(node, Filter) and node.op == "ne" else any(fits)
    if isinstance(node, NotEnded):
        text = plain_text(row.get(node.column))
        day = read_day(text, node.format)
        if node.begins:
            return text is None or (day is not None and day <= node.today)
        return day is not None and day >= node.today
    if isinstance(node, Text):
        return _text_fits(node, plain_text(row.get(node.column)) or "")
    if isinstance(node, Differs):
        one, other = (plain_text(row.get(name)) for name in (node.column, node.other))
        return not one or not other or one.casefold() != other.casefold()
    if loose and node.op in ("eq", "ne", "in") and (cell is None or isinstance(cell, str)):
        given = node.value if isinstance(node.value, list) else [node.value]
        if (cell or "").rstrip().casefold() in {str(value).rstrip().casefold() for value in given}:
            return node.op != "ne"
    return row_matches(row, [node])


def _is_about_blanks(node: Leaf) -> bool:
    return isinstance(node, Filter) and node.op in ("is_null", "not_null")


def _text_fits(node: Text, text: str) -> bool:
    if node.how == "same":
        return same_name(text) in _folded(node.values)
    if node.how == "starts":
        return squeezed(text).startswith(tuple(map(squeezed, node.values)))
    if node.how == "ends":
        # The blank in " CO" is the point: COOPER and TEXACO do not fit.
        return text.casefold().endswith(tuple(value.casefold() for value in node.values))
    return any(plain_letters(value) in plain_letters(text) for value in node.values)


@lru_cache(maxsize=1024)
def _folded(values: tuple[str, ...]) -> frozenset[str]:
    return frozenset(map(same_name, values))


def squeezed(text: str) -> str:
    """A postal code without its blank, so M8Z 1J7 and M8Z1J7 are the same."""
    return text.replace(" ", "").upper()


# Files repeat the same days and cities in every other line.
@lru_cache(maxsize=65_536)
def read_day(text: str | None, layout: str | None) -> date | None:
    if not text:
        return None
    try:
        if layout is None:
            return date.fromisoformat(text[:10])
        # A time can follow the day.
        day = text if " " in layout else text.split()[0]
        return datetime.strptime(day, layout).date()
    except ValueError:
        return None


def day_sql(node: NotEnded, column: str, part: str, size: str) -> str:
    """SQL for a text date such as 12/31/2027 or 3/1/2027. ``part`` and ``size`` are functions."""
    layout, sign = node.format or "", "<=" if node.begins else ">="
    pieces = re.findall(r"%.|[^%]", layout)
    codes = [piece for piece in pieces if len(piece) == 2]
    if sorted(codes) != ["%Y", "%d", "%m"] or any(p.isdigit() for p in pieces if len(p) == 1):
        raise InvalidOptions(f"The date format {layout!r} cannot be compared at the publisher")
    # 3/1/2027 is one letter shorter for each lost zero. The signs between the parts tell where.
    loose = all(len(piece) == 1 for piece in pieces[1::2])
    forms = []
    for month, day in product((2, 1) if loose else (2,), repeat=2):
        widths = {"%Y": 4, "%m": month, "%d": day}
        start, places, checks = 1, {}, []
        for piece in pieces:
            if len(piece) == 1:
                checks.append(f"{part}({column}, {start}, 1) = {_pg_literal(piece)}")
            else:
                taken = f"{part}({column}, {start}, {widths[piece]})"
                places[piece] = taken if piece == "%Y" or widths[piece] == 2 else f"'0' || {taken}"
            start += widths.get(piece, 1)
        if pieces[-1] in ("%m", "%d") and loose:
            full = widths[pieces[-1]] == 2
            checks.append(f"{size}({column}) {'>=' if full else '='} {start - 1}")
        text = " || ".join(places[code] for code in ("%Y", "%m", "%d"))
        forms.append(" AND ".join([*checks, f"{text} {sign} '{node.today:%Y%m%d}'"]))
    return "(" + " OR ".join(f"({form})" for form in forms) + ")"


def matching(column: str, pattern: str | Iterable[str]) -> Node:
    """Exact values, or part of the text when a value starts or ends with ``*``.

    ``* CO$`` fits a text that ends with a blank and CO.
    """
    given = [pattern] if isinstance(pattern, str) else list(pattern)
    ends = tuple(value[1:-1] for value in given if value.startswith("*") and value.endswith("$"))
    values = [v for v in given if not (v.startswith("*") and v.endswith("$"))]
    exact = [value for value in values if not (value.startswith("*") or value.endswith("*"))]
    nodes: list[Node] = [
        Filter(
            column=column,
            op="contains" if value.startswith("*") else "starts_with",
            value=value.strip("*"),
        )
        for value in values
        if value not in exact
    ]
    if ends:
        nodes.append(Text(column, ends, "ends"))
    if exact:
        nodes.insert(0, _one_of(column, exact))
    return nodes[0] if len(nodes) == 1 else AnyOf(tuple(nodes))


def _one_of(column: str, values: Sequence[str]) -> Node:
    if len(values) == 1:
        return Filter(column=column, op="eq", value=values[0])
    lists = [list(values[at : at + _MOST_VALUES]) for at in range(0, len(values), _MOST_VALUES)]
    held = tuple(Filter(column=column, op="in", value=cast(Any, items)) for items in lists)
    return held[0] if len(held) == 1 else AnyOf(held)


def any_of(nodes: Iterable[Node]) -> Node:
    """One of these. Exact values of one column become one list, which keeps addresses short."""
    values: dict[str, list[str]] = {}
    others: list[Node] = []
    waiting = list(nodes)
    while waiting:
        node = waiting.pop(0)
        if isinstance(node, AnyOf):
            waiting = [*node.parts, *waiting]
        elif isinstance(node, Filter) and node.op in ("eq", "in"):
            given = node.value if isinstance(node.value, list) else [node.value]
            values.setdefault(node.column, []).extend(str(value) for value in given)
        else:
            others.append(node)
    held = [_one_of(column, list(dict.fromkeys(texts))) for column, texts in values.items()]
    return held[0] if len(held) == 1 and not others else AnyOf((*held, *others))


def industry_condition(industry: Industry) -> Node | None:
    nodes = tuple(matching(column, value) for column, value in industry.where.items())
    return None if not nodes else nodes[0] if len(nodes) == 1 else AllOf(nodes)


def company_condition(entry: Directory) -> Node | None:
    """What a row must pass to be a company. Every other row is a person."""
    nodes: list[Node] = list(entry.companies_only)
    if entry.company_words:
        nodes.append(any_of(matching(name, words) for name, words in entry.company_words.items()))
    if entry.person_if_same:
        nodes.append(Differs(*entry.person_if_same))
    return AllOf(tuple(nodes)) if nodes else None


# ------------------------------------------------------------------------- a question


@dataclass(frozen=True)
class Question:
    """What to look for in one directory. Empty parts mean no filter."""

    industries: tuple[Industry, ...] = ()
    place: Place | None = None
    words: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    key: tuple[str, ...] = ()
    today: date = field(default_factory=lambda: datetime.now().date())
    # The newest value of the column that marks the current copy, once a reader knows it.
    newest: str | None = None
    # When the caller stops waiting, by the monotonic clock. Rows must be back before that.
    ends: float | None = field(default=None, compare=False, repr=False)


class Uncounted(Enum):
    """Why the publisher did not say how many rows fit, although the rows were read well."""

    FAILED = "failed"
    TOO_SLOW = "too slow"


@dataclass(frozen=True)
class Batch:
    """One reply of a publisher. Each row knows its own position."""

    rows: list[tuple[Token, Row]]
    next: Token | None
    url: str
    total: int | None = None
    people: int | None = None
    # Parts of the question that the publisher did not filter by.
    unsent: frozenset[str] = frozenset()
    where: str | None = None
    newest: str | None = None
    uncounted: Uncounted | None = None


def place_forms(place: Place, part: str) -> list[str]:
    """Every way a table may print the state, country, city or county of the question."""
    value = getattr(place, part)
    if value is None:
        return []
    if part in ("region", "country"):
        name = region_name(value) if part == "region" else country_name(value)
        forms = [value, *spellings(name)]
        if value == "US" and part == "country":
            forms += ["USA", "U.S.A.", "UNITED STATES OF AMERICA", "United States of America"]
        if value == "QC" and part == "region":
            forms += spellings("Québec")
        return list(dict.fromkeys(forms))
    if part == "county":
        return [*spellings(value), *spellings(f"{value} County")]
    names = [form for city in place.cities for form in spellings(city)]
    return list(dict.fromkeys(names))


# A new year or copy counts once it has this part of the rows of the ones before it.
_WHOLE_COPY = 0.6
_COPIES = 6
_COUNT_SECONDS = 25.0
# Asking a large table again after a short wait only doubles its work.
_TABLE_SECONDS = 40.0
PLACE_PARTS = ("city", "region", "postal_code", "county", "country")


def table_parts(entry: Directory, asked: Question) -> dict[str, Node]:
    """The question in terms of the publisher's own columns."""
    parts: dict[str, Node] = {}
    newest = (
        Filter(column=entry.newest, value=asked.newest) if entry.newest and asked.newest else None
    )
    if asked.key:
        # The caller checks whether this row is current and whether it is a company.
        pairs = zip(entry.key_column, asked.key, strict=True)
        same = [Filter(column=column.source[0], op="eq", value=value) for column, value in pairs]
        return {"key": AllOf((*same, *([newest] if newest else ())))}
    current: list[Node] = [*entry.current(asked.today), *([newest] if newest else ())]
    current += [
        matching(name, words)
        for name, words in moving_words(entry.active_words, asked.today).items()
    ]
    for name, words in moving_words(entry.not_words, asked.today).items():
        # A blank cell is not one of these words, and a database needs to hear that.
        blank = Filter(column=name, op="is_null")
        current.append(AnyOf((blank, Not(matching(name, words)))))
    if until := entry.active_until:
        current.append(NotEnded(until.source[0], until.date, asked.today))
    if start := entry.active_from:
        current.append(NotEnded(start.source[0], start.date, asked.today, begins=True))
    if current:
        parts["active"] = AllOf(tuple(current))
    if companies := company_condition(entry):
        parts["companies"] = companies
    wanted = asked.industries or (entry.industries.values() if entry.only_trades else ())
    trades = [industry_condition(industry) for industry in wanted]
    if trades and None not in trades:
        parts["industry"] = any_of(node for node in trades if node)
    if asked.place:
        for name in PLACE_PARTS:
            if name == "city" and entry.in_city(asked.place):
                continue
            if name == "county" and entry.in_county(asked.place):
                continue
            if node := _place_node(entry, asked.place, name):
                parts[name] = node
    if asked.words:
        named = [entry.name_column, *([entry.trade_name_column] if entry.trade_name_column else [])]
        columns = [name for column in named for name in column.source]
        parts["query"] = AllOf(
            tuple(AnyOf(tuple(Text(c, (word,), "holds") for c in columns)) for word in asked.words)
        )
    for need in asked.needs:
        needed = need_column(entry, need)
        if needed and needed.plain:
            parts[f"needs {need}"] = Filter(column=needed.source[0], op="not_null")
    return parts


def asked_parts(entry: Directory, asked: Question) -> set[str]:
    """Names of the parts that need a check, without the ones the whole directory meets."""
    place = asked.place
    parts = {part for part in PLACE_PARTS if place and getattr(place, part)}
    if place and entry.country == (place.country,):
        parts.discard("country")
        if entry.regions == (place.region,) and "address.region" not in entry.columns:
            parts.discard("region")
    if place and entry.in_city(place):
        parts.discard("city")
    if place and entry.in_county(place):
        parts.discard("county")
    return parts | ({"query"} if asked.words else set()) | {f"needs {need}" for need in asked.needs}


def rough_parts(entry: Directory, asked: Question) -> set[str]:
    """Parts where the publisher sends too much, because it can only look inside a longer text."""
    if asked.place is None:
        return set()
    held = {part: entry.columns.get(_field(part)) for part in PLACE_PARTS}
    return {
        part
        for part, column in held.items()
        if getattr(asked.place, part) and column and (column.cut or column.pad)
        if entry.filter_column(part) is None and not entry.is_checked_here(part)
    }


def _field(part: str) -> str:
    return part if part == "county" else f"address.{part}"


def need_column(entry: Directory, need: str) -> Column | None:
    if need == "name":
        return entry.name_column
    if need == "trade_name":
        return entry.trade_name_column
    names = {"street": "address.street", "city": "address.city", "region": "address.region"}
    names |= {"postal_code": "address.postal_code", "country": "address.country"}
    names |= {"license": "license.number"}
    given = (names.get(need, need), f"facts.{need}", f"size.{need}")
    return next((entry.columns[name] for name in given if name in entry.columns), None)


def _longest_word(text: str) -> str:
    return max(re.findall(r"[^\W\d_]+", text), key=len, default=text)


def _place_node(entry: Directory, place: Place, part: str) -> Node | None:
    value = getattr(place, part)
    if value is None:
        return None
    column = entry.filter_column(part)
    held = entry.columns.get(_field(part))
    if entry.reader in TABLE_READERS and entry.is_checked_here(part):
        return None
    if part == "postal_code":
        forms = tuple(dict.fromkeys((value, value.replace(" ", ""))))
        if column is None and held and held.pad and len(held.source) == 1:
            column, forms = held.source[0], tuple(dict.fromkeys((*forms, value.lstrip("0"))))
        if column is not None:
            return Text(column, forms, "starts")
        return Text(held.source[0], forms, "holds") if held and held.cut else None
    if part == "county" and column is None and held and held.values and len(held.source) == 1:
        # The publisher writes a code. Send the code of the county that was asked for.
        wanted = fold_county(value)
        codes = [code for code, name in held.values.items() if fold_county(name) == wanted]
        return _one_of(held.source[0], codes or [value])
    if column is not None:
        same = Text(column, tuple(place_forms(place, part)), "same")
        zips = entry.columns.get("address.postal_code")
        if part == "region" and entry.reader == "table_file" and place.country == "US" and zips:
            in_front = zips.plain or (zips.pattern or "").startswith(r"^(\d{5}")
            if len(zips.source) == 1 and in_front and not zips.pad:
                # A row shows the state of its ZIP code when its own cell is blank.
                starts = Text(zips.source[0], zip_starts(value), "starts")
                return AnyOf((same, AllOf((Filter(column=column, op="is_null"), starts))))
        return same
    if held and held.cut:
        # The longest word finds every way to write the name. The rest is checked here.
        given = {_longest_word(form).lower(): None for form in place_forms(place, part)}
        return Text(held.source[0], tuple(given), "holds")
    return None


# --------------------------------------------------------------------------- the readers


class Reader(ABC):
    # What each piece of a position may be. A cursor can be changed by hand.
    shape: tuple[tuple[type, ...], ...] = ((int,),)

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._marks = Memory(900.0)

    @abstractmethod
    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        """Rows from this position on. ``want`` is how many the caller can still use."""

    def fits(self, token: Token | None) -> bool:
        """This position has the form that this reader writes."""
        if token is None:
            return True
        return len(token) == len(self.shape) and all(
            type(piece) in kinds
            and not (isinstance(piece, int) and not 0 <= piece < 10**9)
            and not (isinstance(piece, str) and len(piece) > 1000)
            for piece, kinds in zip(token, self.shape, strict=True)
        )

    async def one(self, entry: Directory, asked: Question) -> Batch:
        """The rows of one company, by the publisher's own key."""
        return await self.read(entry, asked, None, 50)

    async def _newest(self, entry: Directory, asked: Question) -> str | None:
        """The newest value that marks a whole copy. A year that has only begun is none yet."""

        async def load() -> str | None:
            current = table_parts(entry, Question(today=asked.today)).get("active")
            held: list[Node] = [Filter(column=str(entry.newest), op="not_null")]
            where = self._where(entry, AllOf((*held, *([current] if current else []))))
            copies = [(value, n) for value, n in await self._copies(entry, where) if value]
            for at, (value, count) in enumerate(copies):
                if count >= _WHOLE_COPY * max((n for _, n in copies[at + 1 : at + 3]), default=0):
                    return value
            return None

        return await self._marks.remember(f"{entry.id} {asked.today}", load)

    async def _copies(self, entry: Directory, where: str) -> list[tuple[str | None, int]]:
        """The newest values of the column that marks a copy, each with its number of rows."""
        raise NotImplementedError

    def _where(self, entry: Directory, node: Node) -> str:
        raise NotImplementedError

    def row_url(self, entry: Directory, key: Sequence[str]) -> str:
        """A public address of one row."""
        return entry.homepage

    def table_updated(self, entry: Directory) -> str | None:
        """When the whole table changed last, if the publisher tells it without another request."""
        return None

    async def _get(
        self,
        entry: Directory,
        url: str,
        params: Mapping[str, str | int] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResult:
        if params:
            # Parameters on their own would replace the ones that are in the address.
            url = str(httpx.URL(url).copy_merge_params(params))
        with _same_site(entry):
            result = await self._http.get(url, headers=headers, allowed_hosts=(entry.host,))
        succeed(result, entry)
        return result


@contextmanager
def _same_site(entry: Directory) -> Iterator[None]:
    try:
        yield
    except UnsafeUpstreamURL as exc:
        raise UpstreamError(f"{entry.name} sent us to another site, so it was not read") from exc


def succeed(result: HttpResult, entry: Directory) -> None:
    """Raise with the publisher's own reason, such as the name of a column that is gone."""
    if result.status_code == 414:
        raise InvalidOptions(
            f"This question is too long for {entry.name}. Name one trade in industry"
        )
    try:
        ensure_success(result, provider=entry.name)
    except UpstreamRateLimited:
        raise
    except UpstreamError as exc:
        if reason := _reason(result):
            raise type(exc)(
                f"{exc.message}: {reason}", upstream_status=exc.upstream_status, headers=exc.headers
            ) from exc
        raise


def _reason(result: HttpResult) -> str | None:
    if "json" not in (result.header("content-type") or ""):
        return None
    try:
        body = json.loads(result.content)
    except ValueError:
        return None
    text = body.get("message") if isinstance(body, dict) else None
    # Socrata adds the whole query after the first part.
    return " ".join(text.split("; position:")[0].split())[:200] if isinstance(text, str) else None


async def _beside_rows(entry: Directory, count: Awaitable[T], rows: Sequence[Row]) -> T | Uncounted:
    """A count that is asked for beside the rows, or why there is none. The rows are still
    good. Without rows the count is the only sign that nothing fits, so then it must not fail."""
    try:
        return await count
    except TimeoutError as exc:
        # A large table needs too long every time, so asking again brings nothing more.
        if not rows:
            raise UpstreamError(
                f"{entry.name} sent no rows and did not count in time, so this is not evidence "
                "that no company fits"
            ) from exc
        return Uncounted.TOO_SLOW
    except (UpstreamError, InvalidOptions):
        if not rows:
            raise
        note_unread()
        return Uncounted.FAILED


def _objects(value: JsonValue | None, entry: Directory) -> list[Row]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise UpstreamError(f"{entry.name} sent an answer without rows, so it could not be read")
    return cast(list[Row], value)


def _asked_rows(value: JsonValue | None, entry: Directory) -> list[Row]:
    """Rows with the columns that were asked for. Rows with other columns only are a message or
    another table, and no evidence that nothing fits. A row of nothing but blanks can lack all."""
    rows = _objects(value, entry)
    given = {name for row in rows for name in row}
    asked = {name for source in entry.sources for name in (source, source.split(".")[0])}
    # A portal can add columns of its own, such as :id and _score.
    if given.isdisjoint(asked) and any(not name.startswith((":", "_")) for name in given):
        raise UpstreamError(f"{entry.name} sent rows without its columns. The layout changed.")
    return rows


def _whole(value: JsonValue | None, entry: Directory) -> int:
    """A count, which some publishers send as text."""
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UpstreamError(f"{entry.name} sent no row count, so its answer could not be read")
    return value


def _agree(entry: Directory, total: int | None, offset: int, rows: Sequence[Row]) -> None:
    if not rows and total and offset < total:
        raise UpstreamError(
            f"{entry.name} counts {total:,} rows and sent none, so this is not evidence that no "
            "company fits"
        )


def _offset_batch(rows: list[Row], offset: int, want: int, total: int | None, **more: Any) -> Batch:
    """Rows of a table that is read by offset."""
    end = offset + len(rows)
    left = end < total if total is not None else len(rows) >= want
    return Batch(
        rows=[([offset + n], row) for n, row in enumerate(rows)],
        next=[end] if rows and left else None,
        total=total,
        **more,
    )


def _start(token: Token | None) -> int:
    return int(cast(int, token[0])) if token else 0


class SqlReader(Reader):
    """A table that answers questions in SQL and counts its rows."""

    # The offset, the number of rows and the newest copy that the first page found.
    shape = ((int,), (int, type(None)), (str, type(None)))
    # A short answer is the end of the list. Map servers also stop for reasons of their own.
    sends_all_it_can = True

    @abstractmethod
    async def _rows(
        self, entry: Directory, where: str, offset: int, want: int
    ) -> tuple[list[Row], str]:
        """Rows from this position on, and the address they came from."""

    @abstractmethod
    async def _line(self, entry: Directory, pick: str, where: str) -> Row: ...

    @abstractmethod
    def _sql(self, entry: Directory, node: Node) -> str: ...

    def _where(self, entry: Directory, node: Node) -> str:
        return self._sql(entry, node)

    @abstractmethod
    def _counts(self, entry: Directory, people: str | None) -> str:
        """SQL that counts the rows as total, and the companies among them as companies."""

    @abstractmethod
    def _name(self, column: str) -> str: ...

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        offset, size, newest = _start(token), None, asked.newest
        if token is not None:
            size, newest = cast(int | None, token[1]), cast(str | None, token[2])
        elif entry.newest and newest is None:
            newest = await self._newest(entry, asked)
        asked = replace(asked, newest=newest)
        parts = table_parts(entry, asked)
        companies = parts.pop("companies", None)
        base = " AND ".join(self._sql(entry, node) for node in parts.values())
        people = self._sql(entry, companies) if companies else None
        where = " AND ".join(text for text in (base, people) if text)
        rows, url = await self._rows(entry, where, offset, want)
        total = left_out = None
        uncounted: Uncounted | None = None
        # Fewer rows than wanted are all of them, so a slow table needs no second question.
        whole = self.sends_all_it_can and 0 < len(rows) < want and not (people or entry.repeats)
        if token is None and not asked.key and whole:
            total = size = len(rows)
        elif token is None and not asked.key:
            counted = await _beside_rows(entry, self._count(entry, people, base, asked.ends), rows)
            if isinstance(counted, Uncounted):
                uncounted = counted
            else:
                total, left_out = counted
            size = None if entry.repeats else total
        if token and size and not rows and offset < size:
            raise UpstreamRejected(
                f"{entry.name} counts {size:,} rows and sent none, so this is not evidence that no "
                "company fits. The count is the one of the first page, so the list may have become "
                "shorter. Start again without the cursor."
            )
        _agree(entry, None if token else total, offset, rows)
        end = offset + len(rows)
        left = end < size if size is not None else len(rows) >= want
        return Batch(
            rows=[([offset + n, size, newest], row) for n, row in enumerate(rows)],
            next=[end, size, newest] if rows and left else None,
            url=url,
            total=total,
            people=left_out,
            newest=newest,
            uncounted=uncounted,
        )

    async def _count(
        self, entry: Directory, people: str | None, where: str, ends: float | None
    ) -> tuple[int, int | None]:
        """How many rows are companies, and how many are people."""
        left = _COUNT_SECONDS if ends is None else ends - time.monotonic() - 1
        async with asyncio.timeout(max(0, min(left, _COUNT_SECONDS))):
            line = await self._line(entry, self._counts(entry, people), where)
        total = _whole(line.get("total"), entry)
        if not people:
            return total, None
        found = _whole(line.get("companies"), entry) if total else 0
        return found, max(0, total - found)

    async def _copies(self, entry: Directory, where: str) -> list[tuple[str | None, int]]:
        name = self._name(str(entry.newest))
        lines = await self._groups(entry, name, where)
        return [
            (plain_text(line.get("newest")), _whole(line.get("total"), entry)) for line in lines
        ]

    @abstractmethod
    async def _groups(self, entry: Directory, name: str, where: str) -> list[Row]:
        """The highest values of a column as newest, each with its rows as total."""

    async def one(self, entry: Directory, asked: Question) -> Batch:
        if entry.repeats and (current := table_parts(entry, replace(asked, key=())).get("active")):
            # With hundreds of rows for one company, the first ones can all be old.
            same = table_parts(entry, asked)["key"]
            batch = await self._some(entry, AllOf((same, current)))
            if batch.rows:
                return batch
        batch = await super().one(entry, asked)
        if entry.newest and not batch.rows:
            # The company is in an older copy only.
            batch = await self._some(entry, table_parts(entry, asked)["key"])
        return batch

    async def _some(self, entry: Directory, node: Node) -> Batch:
        held, url = await self._rows(entry, self._sql(entry, node), 0, 50)
        rows = [(cast(Token, [0, None, None]), row) for row in held]
        return Batch(rows=rows, next=None, url=url)


class Socrata(SqlReader):
    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__(settings, http)
        # Views that do not know when a row was written.
        self._undated: set[str] = set()

    async def _rows(
        self, entry: Directory, where: str, offset: int, want: int
    ) -> tuple[list[Row], str]:
        columns = soql_select(dict.fromkeys(source.split(".")[0] for source in entry.sources))
        params: dict[str, str | int] = {
            "$select": f"{columns},{ROW_UPDATED}",
            "$order": ",".join(
                [*(soql_order(c.source[0], False, False) for c in entry.key_column), ":id"]
            ),
            "$limit": want,
        }
        if offset:
            params["$offset"] = offset
        if where:
            params["$where"] = where
        if entry.id not in self._undated:
            try:
                result = await self._query(entry, params)
                return _asked_rows(result.json(), entry), result.url
            except UpstreamError as exc:
                if exc.upstream_status != 400 or ROW_UPDATED not in exc.message:
                    raise
                self._undated.add(entry.id)
        result = await self._query(entry, params | {"$select": columns})
        return _asked_rows(result.json(), entry), result.url

    async def _line(self, entry: Directory, pick: str, where: str) -> Row:
        params: dict[str, str | int] = {"$select": pick}
        if where:
            params["$where"] = where
        rows = _objects((await self._query(entry, params)).json(), entry)
        return rows[0] if rows else {}

    async def _groups(self, entry: Directory, name: str, where: str) -> list[Row]:
        params: dict[str, str | int] = {
            "$select": f"{name} as newest,count(*) as total",
            "$where": where,
            "$group": name,
            "$order": f"{name} DESC",
            "$limit": _COPIES,
        }
        return _objects((await self._query(entry, params)).json(), entry)

    def _name(self, column: str) -> str:
        return _soql_column(column)

    def _counts(self, entry: Directory, people: str | None) -> str:
        if not entry.repeats:
            held = f",sum(case({people},1,true,0)) as companies" if people else ""
            return f"count(*) as total{held}"
        key = " || '|' || ".join(f"{_soql_column(c.source[0])}::text" for c in entry.key_column)
        held = f",count(distinct case({people},{key})) as companies" if people else ""
        return f"count(distinct {key}) as total{held}"

    def _sql(self, entry: Directory, node: Node) -> str:
        return compiled(node, _soql_leaf, (" AND ", " OR "))

    async def _query(self, entry: Directory, params: dict[str, str | int]) -> HttpResult:
        # The same setting that other Socrata sources use.
        token = self._settings.socrata_app_token
        headers = {"X-App-Token": token} if token else None
        try:
            # With a token the newer address gives the same answer.
            with replaceable() if token else nullcontext():
                result = await self._http.get(
                    f"{entry.base}/resource/{entry.dataset}.json",
                    params=params,
                    headers=headers,
                    allowed_hosts=(entry.host,),
                    timeout_seconds=_TABLE_SECONDS,
                )
                if result.status_code == 429:
                    raise UpstreamRateLimited(
                        f"{entry.host} is limiting anonymous requests. Wait, or set a free Socrata "
                        "app token in PERGAMON_SOCRATA_APP_TOKEN",
                        upstream_status=429,
                        details={"free_token_help": _TOKEN_HELP},
                    )
        except UpstreamRateLimited:
            if not token:
                raise
            result = await self._http.post_json(
                f"{entry.base}/api/v3/views/{entry.dataset}/query.json",
                json_body=soda3_body(params),
                headers=headers,
                allowed_hosts=(entry.host,),
                timeout_seconds=SODA3_TIMEOUT_SECONDS,
            )
        succeed(result, entry)
        return result

    def row_url(self, entry: Directory, key: Sequence[str]) -> str:
        query = "&".join(
            f"{column.source[0]}={quote(value, safe='')}"
            for column, value in zip(entry.key_column, key, strict=True)
        )
        return f"{entry.base}/resource/{entry.dataset}.json?{query}"


def _soql_leaf(node: Leaf) -> str:
    if isinstance(node, Filter):
        return soql_where([node])
    column = _soql_column(node.column)
    if isinstance(node, Differs):
        other = _soql_column(node.other)
        return f"({column} IS NULL OR {other} IS NULL OR upper({column}) != upper({other}))"
    if isinstance(node, Text):
        if node.how == "same":
            return compiled(_one_of(node.column, node.values), _soql_leaf, (" AND ", " OR "))
        if node.how == "ends":
            likes = (f"upper({column}) like {_soql_literal('%' + t)}" for t in _shouted(node))
            return "(" + " OR ".join(likes) + ")"
        function = "starts_with" if node.how == "starts" else "contains"
        # A ZIP code can be a number, and a number has no capitals.
        found = [
            f"{function}(upper({column}::text),{_soql_literal(text)})" for text in _shouted(node)
        ]
        return found[0] if len(found) == 1 else "(" + " OR ".join(found) + ")"
    sign = "<=" if node.begins else ">="
    found_day = (
        day_sql(node, column, "substring", "length")
        if node.format
        else f"{column} {sign} '{node.today.isoformat()}'"
    )
    return f"({column} IS NULL OR {found_day})" if node.begins else found_day


def _shouted(node: Text) -> list[str]:
    """Each value in capitals, with and without its accents."""
    forms = [form for value in node.values for form in (value, without_accents(value))]
    return list(dict.fromkeys(form.upper() for form in forms))


class Ckan(SqlReader):
    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        if entry.sql:
            return await super().read(entry, asked, token, want)
        return await self._search(entry, table_parts(entry, asked), _start(token), max(want, 100))

    async def _rows(
        self, entry: Directory, where: str, offset: int, want: int
    ) -> tuple[list[Row], str]:
        fields = ",".join(_pg_identifier(name) for name in entry.sources)
        order = ",".join(_pg_identifier(column.source[0]) for column in entry.key_column)
        result = await self._run(
            entry, f"SELECT {fields}", where, f" ORDER BY {order} LIMIT {want} OFFSET {offset}"
        )
        return _asked_rows(self._reply(result, entry).get("records"), entry), result.url

    async def _line(self, entry: Directory, pick: str, where: str) -> Row:
        rows = self._held(await self._run(entry, f"SELECT {pick}", where, ""), entry)
        return rows[0] if rows else {}

    async def _groups(self, entry: Directory, name: str, where: str) -> list[Row]:
        tail = f" GROUP BY {name} ORDER BY {name} DESC LIMIT {_COPIES}"
        select = f"SELECT {name} AS newest, count(*) AS total"
        return self._held(await self._run(entry, select, where, tail), entry)

    async def _run(self, entry: Directory, select: str, where: str, tail: str) -> HttpResult:
        table = _pg_identifier(str(entry.dataset))
        sql = f"{select} FROM {table}{f' WHERE {where}' if where else ''}{tail}"
        return await self._get(
            entry, f"{entry.base}/api/3/action/datastore_search_sql", {"sql": sql}
        )

    def _held(self, result: HttpResult, entry: Directory) -> list[Row]:
        return _objects(self._reply(result, entry).get("records"), entry)

    def _name(self, column: str) -> str:
        return _pg_identifier(column)

    def _counts(self, entry: Directory, people: str | None) -> str:
        if not entry.repeats:
            held = f", sum(CASE WHEN {people} THEN 1 ELSE 0 END) AS companies" if people else ""
            return f"count(*) AS total{held}"
        columns = ", '|', ".join(_pg_identifier(column.source[0]) for column in entry.key_column)
        key = f"concat({columns})"
        firm = f"count(DISTINCT CASE WHEN {people} THEN {key} END)"
        held = f", {firm} AS companies" if people else ""
        return f"count(DISTINCT {key}) AS total{held}"

    def _sql(self, entry: Directory, node: Node) -> str:
        return compiled(node, _ckan_leaf, (" AND ", " OR "))

    async def _search(
        self, entry: Directory, parts: dict[str, Node], offset: int, size: int
    ) -> Batch:
        """The simple CKAN search takes exact values only. The rest is checked here."""
        exact: list[Filter] = []
        unsent: set[str] = set()
        for name, node in parts.items():
            simple = _flat(node)
            whole = [*exact, *(simple or [])]
            if simple is not None and ckan_exact(whole) is not None:
                exact = whole
            else:
                unsent.add(name)
        params: dict[str, str | int] = {
            "resource_id": str(entry.dataset),
            "limit": size,
            "offset": offset,
            "fields": ",".join(entry.sources),
            "sort": ",".join(column.source[0] for column in entry.key_column),
        }
        if exact:
            params["filters"] = ckan_exact(exact) or "{}"
        result = await self._get(entry, f"{entry.base}/api/3/action/datastore_search", params)
        held = self._reply(result, entry)
        rows, total = _asked_rows(held.get("records"), entry), _whole(held.get("total"), entry)
        _agree(entry, total, offset, rows)
        batch = _offset_batch(rows, offset, size, total, url=result.url, unsent=frozenset(unsent))
        return replace(
            batch,
            rows=[([*token, None, None], row) for token, row in batch.rows],
            next=[*batch.next, None, None] if batch.next else None,
        )

    @staticmethod
    def _reply(result: HttpResult, entry: Directory) -> Row:
        reply = result.json()
        held = reply.get("result") if isinstance(reply, dict) and reply.get("success") else None
        if not isinstance(held, dict):
            raise UpstreamError(f"{entry.name} sent an answer that could not be read")
        return held


def _ckan_leaf(node: Leaf) -> str:
    if isinstance(node, Filter):
        return ckan_where([node])
    column = _pg_identifier(node.column)
    if isinstance(node, Differs):
        other = _pg_identifier(node.other)
        return f"({column} IS NULL OR {other} IS NULL OR upper({column}) <> upper({other}))"
    if isinstance(node, Text):
        return _ckan_text(node, column)
    sign = "<=" if node.begins else ">="
    # CKAN allows substr. Socrata has only substring.
    found = (
        day_sql(node, column, "substr", "length")
        if node.format
        else f"{column} {sign} '{node.today.isoformat()}'"
    )
    return f"({column} IS NULL OR {found})" if node.begins else found


def _ckan_text(node: Text, column: str) -> str:
    if node.how == "starts":
        # concat turns a number into text. CKAN does not allow CAST.
        found = [f"concat({column}) ILIKE {_like(value, '', '%')}" for value in node.values]
        return "(" + " OR ".join(found) + ")"
    if node.how == "ends":
        found = [f"rtrim({column}) ILIKE {_like(value, '%', '')}" for value in node.values]
        return "(" + " OR ".join(found) + ")"
    old, new = map(_pg_literal, LETTERS)
    text = f"btrim(translate(lower({column}), {old}, {new}))"
    values = list(dict.fromkeys(plain_letters(value) for value in node.values))
    if node.how == "same":
        return f"{text} IN ({', '.join(map(_pg_literal, values))})"
    return "(" + " OR ".join(f"{text} LIKE {_like(value, '%', '%')}" for value in values) + ")"


def _like(value: str, before: str, after: str) -> str:
    return _pg_literal(before + re.sub(r"([\\%_])", r"\\\1", value) + after)


def _flat(node: Node) -> list[Filter] | None:
    """The filters of a condition that has no choices in it."""
    if isinstance(node, Filter):
        return [node]
    if isinstance(node, Text):
        found = _as_filters(node) if node.how != "ends" else []
        return found if len(found) == 1 else None
    if isinstance(node, AnyOf):
        return _flat(node.parts[0]) if len(node.parts) == 1 else None
    if isinstance(node, AllOf):
        held = [_flat(part) for part in node.parts]
        return None if None in held else [f for part in held for f in part or ()]
    return None


def _as_filters(node: Text) -> list[Filter]:
    """The same condition for publishers that take plain filters. Any one of them is enough."""
    if node.how == "same":
        values = cast(Any, list(node.values[:_MOST_VALUES]))
        return [Filter(column=node.column, op="in", value=values)]
    word: Literal["starts_with", "contains"] = "starts_with" if node.how == "starts" else "contains"
    return [Filter(column=node.column, op=word, value=text) for text in _shouted(node)]


class Opendatasoft(Reader):
    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        parts, offset = table_parts(entry, asked), _start(token)
        companies = parts.pop("companies", None)
        base = " and ".join(self._sql(node) for node in parts.values())
        people = companies and self._sql(companies)
        if offset >= 10_000:
            raise InvalidOptions(
                f"{entry.name} gives 10,000 rows for one question. Add a place or an industry."
            )
        want = min(want, 100, 10_000 - offset)
        params: dict[str, str | int] = {
            "select": odsql_select(entry.sources),
            "limit": want,
            "offset": offset,
            "order_by": ",".join(odsql_order(c.source[0], False) for c in entry.key_column),
        }
        if where := " and ".join(text for text in (base, people) if text):
            params["where"] = where
        url = f"{entry.base}/api/explore/v2.1/catalog/datasets/{entry.dataset}/records"
        result = await self._get(entry, url, params)
        reply = result.json()
        held = reply if isinstance(reply, dict) else {}
        rows = _asked_rows(held.get("results"), entry)
        total = _whole(held.get("total_count"), entry)
        left_out: int | None = None
        uncounted: Uncounted | None = None
        if people and token is None:

            async def everyone() -> int:
                asking: dict[str, str | int] = {"limit": 0} | ({"where": base} if base else {})
                counted = (await self._get(entry, url, asking)).json()
                line = counted.get("total_count") if isinstance(counted, dict) else None
                return _whole(line, entry)

            whole = await _beside_rows(entry, everyone(), rows)
            if isinstance(whole, Uncounted):
                uncounted = whole
            else:
                left_out = max(0, whole - total)
        _agree(entry, total, offset, rows)
        return replace(
            _offset_batch(rows, offset, want, total, url=result.url, people=left_out),
            uncounted=uncounted,
        )

    def _sql(self, node: Node) -> str:
        return compiled(node, self._leaf, (" and ", " or "))

    @staticmethod
    def _leaf(node: Leaf) -> str:
        if isinstance(node, Filter):
            return odsql_where([node])
        if isinstance(node, Text):
            return "(" + " or ".join(odsql_where([f]) for f in _as_filters(node)) + ")"
        if isinstance(node, Differs) or node.format:
            raise InvalidOptions("Opendatasoft needs a real date column for active_until")
        word: Literal["lte", "gte"] = "lte" if node.begins else "gte"
        found = odsql_where([Filter(column=node.column, op=word, value=node.today.isoformat())])
        if not node.begins:
            return found
        return f"({odsql_where([Filter(column=node.column, op='is_null')])} or {found})"


_NUMBERS = frozenset(
    f"esriFieldType{name}"
    for name in ("OID", "SmallInteger", "Integer", "BigInteger", "Single", "Double")
)
# Counted as it is sent, with its percent signs. Some map servers answer 404 from 2,300 letters on.
_LONG_ADDRESS = 1900


class ArcGis(SqlReader):
    """One layer of an ArcGIS feature or map service, as the map portals of states have them."""

    sends_all_it_can = False

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__(settings, http)
        self._layers = Memory(900.0)
        self._types: dict[str, dict[str, str]] = {}
        self._edited: dict[str, str | None] = {}

    def table_updated(self, entry: Directory) -> str | None:
        return self._edited.get(entry.id)

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        most = await self._layer(entry)
        return await super().read(entry, asked, token, min(want, most))

    async def one(self, entry: Directory, asked: Question) -> Batch:
        await self._layer(entry)
        return await super().one(entry, asked)

    async def _groups(self, entry: Directory, name: str, where: str) -> list[Row]:
        count = {"statisticType": "count", "onStatisticField": name, "outStatisticFieldName": "n"}
        asking: dict[str, str | int] = {
            "where": where or "1=1",
            "outStatistics": json.dumps([count]),
            "groupByFieldsForStatistics": name,
            "orderByFields": f"{name} DESC",
            "returnGeometry": "false",
        }
        reply = await self._ask(entry, self._url(entry), asking)
        rows = [_attributes(item, entry) for item in _objects(reply.get("features"), entry)]
        # Some services answer in capitals, and some give the groups in no order.
        lines = [{key.lower(): value for key, value in row.items()} for row in rows]
        found: list[Row] = [
            {
                "newest": self._dated(entry, {name: line.get(name.lower())})[name],
                "total": line.get("n"),
            }
            for line in lines
        ]
        return sorted(found, key=lambda x: str(x["newest"]), reverse=True)[:_COPIES]

    async def _layer(self, entry: Directory) -> int:
        """Learn the types of the columns, and how many rows the service gives at once."""

        async def load() -> tuple[dict[str, str], int, str | None]:
            layer = await self._ask(entry, f"{entry.base}/{entry.dataset}", {})
            listed = layer.get("fields")
            types = {
                str(item["name"]): str(item.get("type"))
                for item in (listed if isinstance(listed, list) else [])
                if isinstance(item, dict) and item.get("name")
            }
            if not types:
                raise UpstreamError(f"{entry.name} sent no list of its columns")
            if lost := [name for name in entry.sources if name not in types]:
                raise UpstreamError(
                    f"{entry.name} no longer has the column {lost[0]!r}. The layout changed."
                )
            most = layer.get("maxRecordCount")
            held = layer.get("editingInfo")
            edits = held if isinstance(held, dict) else {}
            # The last change of the rows. Older services know only the last change of anything.
            edited = edits.get("dataLastEditDate") or edits.get("lastEditDate")
            known = type(edited) is int and 0 < edited < 1e14
            moment = _moment(cast(int, edited)).isoformat() if known else None
            return types, most if isinstance(most, int) and most > 0 else 1000, moment

        held = await self._layers.remember(entry.id, load)
        self._types[entry.id], most, self._edited[entry.id] = held
        return most

    async def _ask(self, entry: Directory, url: str, params: Mapping[str, str | int]) -> Row:
        params = {**params, "f": "json"}
        if len(str(httpx.URL(url).copy_merge_params(params))) > _LONG_ADDRESS:
            form = {name: str(value) for name, value in params.items()}
            result = await self._http.post_form(url, form=form, allowed_hosts=(entry.host,))
            succeed(result, entry)
        else:
            result = await self._get(entry, url, params)
        reply = result.json()
        if not isinstance(reply, dict) or "error" in reply:
            # These services answer a mistake with status 200.
            held = reply.get("error") if isinstance(reply, dict) else None
            said = _said(held) if isinstance(held, dict) else ""
            if "nested too deeply" in said:
                raise InvalidOptions(
                    f"This question is too long for {entry.name}. Name one trade in industry"
                )
            raise UpstreamError(f"{entry.name} refused the question{f': {said}' if said else ''}")
        return reply

    async def _rows(
        self, entry: Directory, where: str, offset: int, want: int
    ) -> tuple[list[Row], str]:
        params: dict[str, str | int] = {
            "where": where or "1=1",
            "outFields": ",".join(entry.sources),
            "returnGeometry": "false",
            "orderByFields": ",".join(column.source[0] for column in entry.key_column),
            "resultOffset": offset,
            "resultRecordCount": want,
        }
        rows: list[Row] = []
        while len(rows) < want:
            # The size of a reply has a limit too, so a page can end early and say so.
            more = {"resultOffset": offset + len(rows), "resultRecordCount": want - len(rows)}
            reply = await self._ask(entry, self._url(entry), {**params, **more})
            features = _objects(reply.get("features"), entry)
            rows += [self._dated(entry, _attributes(item, entry)) for item in features]
            if not features or reply.get("exceededTransferLimit") is not True:
                break
        return rows, str(httpx.URL(self._url(entry)).copy_merge_params({**params, "f": "html"}))

    def _dated(self, entry: Directory, row: Row) -> Row:
        """Days come as milliseconds since 1970."""
        types = self._types[entry.id]
        return {
            name: _moment(value).date().isoformat()
            if types.get(name) == "esriFieldTypeDate" and isinstance(value, (int, float))
            else value
            for name, value in row.items()
        }

    def _url(self, entry: Directory) -> str:
        return f"{entry.base}/{entry.dataset}/query"

    async def _line(self, entry: Directory, pick: str, where: str) -> Row:
        async def count(condition: str) -> JsonValue:
            asked = {"where": condition or "1=1", "returnCountOnly": "true"}
            if entry.repeats:
                # Right for one column only. With two names some services count every row again.
                key = entry.key_column[0].source[0]
                asked |= {"outFields": key, "returnDistinctValues": "true"}
                asked |= {"returnGeometry": "false"}
            return (await self._ask(entry, self._url(entry), asked)).get("count")

        total = await count(where)
        if not pick:
            return {"total": total}
        return {
            "total": total,
            "companies": await count(" AND ".join(text for text in (where, pick) if text)),
        }

    def _counts(self, entry: Directory, people: str | None) -> str:
        return people or ""

    def row_url(self, entry: Directory, key: Sequence[str]) -> str:
        types = self._types.get(entry.id, {})
        where = " AND ".join(
            f"{column.source[0]} = {_arc_value(types.get(column.source[0], ''), value)}"
            for column, value in zip(entry.key_column, key, strict=True)
        )
        return f"{self._url(entry)}?where={quote(where, safe='')}&outFields=*&f=html"

    def _name(self, column: str) -> str:
        return column

    def _sql(self, entry: Directory, node: Node) -> str:
        types = self._types.get(entry.id, {})
        return compiled(node, lambda leaf: _arc_leaf(leaf, types), (" AND ", " OR "))


def _moment(milliseconds: float) -> datetime:
    return datetime.fromtimestamp(milliseconds / 1000, UTC)


def _said(error: Row) -> str:
    """The reason of an ArcGIS service. It can stand in either of two places."""
    more = error.get("details")
    texts = [error.get("message"), *(more if isinstance(more, list) else [])]
    return " ".join(text for item in texts if (text := plain_text(item)))[:300]


def _attributes(item: Row, entry: Directory) -> Row:
    held = item.get("attributes")
    if not isinstance(held, dict):
        raise UpstreamError(f"{entry.name} sent an answer without rows, so it could not be read")
    return held


def _arc_value(kind: str, value: Any) -> str:
    if kind in _NUMBERS and re.fullmatch(r"-?\d+(\.\d+)?", str(value)):
        return str(value)
    if kind == "esriFieldTypeDate":
        return f"DATE {_pg_literal(str(value))}"
    return _pg_literal(str(value))


def _arc_leaf(node: Leaf, types: Mapping[str, str]) -> str:
    column = node.column
    kind = types.get(column, "")
    if not re.fullmatch(r"\w+(\.\w+)*", column):
        raise InvalidOptions(f"{column!r} is not a column of an ArcGIS layer")
    if isinstance(node, Differs):
        return (
            f"({column} IS NULL OR {node.other} IS NULL OR UPPER({column}) <> UPPER({node.other}))"
        )
    if isinstance(node, NotEnded):
        if node.format:
            raise InvalidOptions("arcgis needs a real date column for active_until")
        found = f"{column} {'<=' if node.begins else '>='} " + _arc_value(kind, node.today)
        return f"({column} IS NULL OR {found})" if node.begins else found
    if isinstance(node, Text):
        texts, how = _shouted(node), node.how
    elif node.op in ("contains", "starts_with"):
        texts, how = [str(node.value).upper()], "holds" if node.op == "contains" else "starts"
    elif node.op in ("is_null", "not_null"):
        return f"{column} IS {'NOT ' if node.op == 'not_null' else ''}NULL"
    else:
        given = node.value if isinstance(node.value, list) else [node.value]
        if kind in _NUMBERS and any(not re.fullmatch(r"-?\d+(\.\d+)?", str(v)) for v in given):
            return "1=0"
        values = ", ".join(_arc_value(kind, value) for value in given)
        sign = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
        return (
            f"{column} IN ({values})" if node.op == "in" else f"{column} {sign[node.op]} {values}"
        )
    text = f"CAST({column} AS VARCHAR(30))" if kind in _NUMBERS else f"UPPER({column})"
    if how == "same":
        return f"{text} IN ({', '.join(map(_pg_literal, texts))})"
    head, tail = "" if how == "starts" else "%", "" if how == "ends" else "%"
    # One sign of any kind stands for a percent sign or a bar, because services differ on escapes.
    likes = (_pg_literal(head + re.sub(r"[%_]", "_", value) + tail) for value in texts)
    return "(" + " OR ".join(f"{text} LIKE {like}" for like in likes) + ")"


_LUCENE = re.compile(r'([+\-!(){}\[\]^"~*?:\\/&|<>=\s])')


class DataFair(Reader):
    """The table service of ADEME and other French publishers."""

    shape = ((str,), (int,))

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        if entry.newest and asked.newest is None:
            asked = replace(asked, newest=await self._newest(entry, asked))
        parts = table_parts(entry, asked)
        companies = parts.pop("companies", None)
        base = " AND ".join(self._sql(node) for node in parts.values())
        people = companies and self._sql(companies)
        after, skip = (str(token[0]), int(cast(int, token[1]))) if token else ("", 0)
        size = min(want + skip, 1000)
        params: dict[str, str | int] = {"select": ",".join(entry.sources), "size": size}
        if where := " AND ".join(text for text in (base, people) if text):
            params["qs"] = where
        if after:
            params["after"] = after
        url = f"{entry.base}/{entry.dataset}/lines"
        result = await self._get(entry, url, params)
        reply = result.json()
        held = reply if isinstance(reply, dict) else {}
        rows = _asked_rows(held.get("results"), entry)
        # Only the first page has a count.
        total = _whole(held.get("total"), entry) if not after else None
        _agree(entry, total, 0, rows)
        left_out: int | None = None
        uncounted: Uncounted | None = None
        if people and token is None:

            async def everyone() -> int:
                asking: dict[str, str | int] = {"size": 0} | ({"qs": base} if base else {})
                counted = (await self._get(entry, url, asking)).json()
                return _whole(counted.get("total") if isinstance(counted, dict) else None, entry)

            whole = await _beside_rows(entry, everyone(), rows)
            if isinstance(whole, Uncounted):
                uncounted = whole
            else:
                left_out = max(0, whole - (total or 0))
        link = held.get("next")
        found = parse_qs(urlsplit(link).query).get("after") if isinstance(link, str) else None
        return Batch(
            rows=[(cast(Token, [after, n]), row) for n, row in enumerate(rows)][skip:],
            next=[found[0], 0] if found and len(rows) == size else None,
            total=total,
            people=left_out,
            url=result.url,
            newest=asked.newest,
            uncounted=uncounted,
        )

    async def _copies(self, entry: Directory, where: str) -> list[tuple[str | None, int]]:
        asking: dict[str, str | int] = {"field": str(entry.newest), "sort": "-key", "qs": where}
        asking |= {"size": 0, "agg_size": _COPIES}
        url = f"{entry.base}/{entry.dataset}/values_agg"
        reply = (await self._get(entry, url, asking)).json()
        lines = _objects(reply.get("aggs") if isinstance(reply, dict) else None, entry)
        return [(plain_text(x.get("value")), _whole(x.get("total"), entry)) for x in lines]

    def _where(self, entry: Directory, node: Node) -> str:
        return self._sql(node)

    def _sql(self, node: Node) -> str:
        return compiled(node, self._leaf, (" AND ", " OR "))

    @classmethod
    def _leaf(cls, node: Leaf) -> str:
        if isinstance(node, Differs):
            raise InvalidOptions("data_fair cannot compare two columns")
        if isinstance(node, NotEnded):
            if node.format:
                raise InvalidOptions("data_fair needs a real date column for active_until")
            if node.begins:
                return f"(NOT _exists_:{node.column} OR {node.column}:[* TO {node.today}])"
            return f"{node.column}:[{node.today.isoformat()} TO *]"
        if isinstance(node, Text):
            if node.how == "starts" and re.fullmatch(r"\d{5}", node.values[0]):
                # A whole code. Some tables hold it as a number, which has no beginning.
                return cls._leaf(Filter(column=node.column, value=node.values[0]))
            return "(" + " OR ".join(cls._leaf(f) for f in _as_filters(node)) + ")"
        if not re.fullmatch(r"[\w.]+", node.column):
            raise InvalidOptions(f"{node.column!r} is not a column ID on this portal")
        if node.op in ("is_null", "not_null"):
            return ("NOT " if node.op == "is_null" else "") + f"_exists_:{node.column}"
        given = node.value if isinstance(node.value, list) else [node.value]
        texts = [str(value).lower() if isinstance(value, bool) else str(value) for value in given]
        if node.op in ("eq", "in", "ne"):
            quoted = (text.replace("\\", "\\\\").replace('"', '\\"') for text in texts)
            found = f"{node.column}:(" + " OR ".join(f'"{text}"' for text in quoted) + ")"
            return f"NOT {found}" if node.op == "ne" else found
        if node.op in ("contains", "starts_with"):
            # Text is compared letter by letter, capitals included.
            forms = dict.fromkeys(f for text in texts for f in spellings(text))
            head = "*" if node.op == "contains" else ""
            wild = (head + _LUCENE.sub(r"\\\1", form) + "*" for form in forms)
            return f"{node.column}:(" + " OR ".join(wild) + ")"
        low, high = {"gt": ("{", "}"), "gte": ("[", "]"), "lt": ("{", "}"), "lte": ("[", "]")}[
            node.op
        ]
        span = f"{texts[0]} TO *" if node.op.startswith("gt") else f"* TO {texts[0]}"
        return f"{node.column}:{low}{span}{high}"


class Dkan(Reader):
    """The table service of data.cms.gov/provider-data and other DKAN sites."""

    _WORDS = {"eq": "=", "ne": "<>", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        offset, size = _start(token), max(want, 100)
        params: dict[str, str | int] = {"limit": size, "offset": offset, "count": "true"}
        params |= {"schema": "false", "keys": "true"}
        params |= {f"properties[{n}]": name for n, name in enumerate(entry.sources)}
        for n, column in enumerate(entry.key_column):
            params |= {f"sorts[{n}][property]": column.source[0], f"sorts[{n}][order]": "asc"}
        unsent, at = set(), 0
        for name, node in table_parts(entry, asked).items():
            simple = _flat(node)
            sent = [self._condition(f) for f in simple or ()]
            if simple is None or None in sent:
                unsent.add(name)
                continue
            for column_name, word, value in (c for c in sent if c):
                base = f"conditions[{at}]"
                params |= {f"{base}[property]": column_name, f"{base}[operator]": word}
                if isinstance(value, list):
                    params |= {f"{base}[value][{n}]": str(v) for n, v in enumerate(value)}
                else:
                    params[f"{base}[value]"] = str(value)
                at += 1
        result = await self._get(entry, f"{entry.base}/datastore/query/{entry.dataset}/0", params)
        reply = result.json()
        held = reply if isinstance(reply, dict) else {}
        rows, total = _asked_rows(held.get("results"), entry), _whole(held.get("count"), entry)
        _agree(entry, total, offset, rows)
        return _offset_batch(rows, offset, size, total, url=result.url, unsent=frozenset(unsent))

    def _condition(self, node: Filter) -> tuple[str, str, JsonValue] | None:
        if node.op == "in":
            return node.column, "in", cast(JsonValue, node.value)
        if node.op in ("contains", "starts_with"):
            text = str(node.value)
            if re.search(r"[%_\\]", text):
                return None
            return node.column, "like", f"%{text}%" if node.op == "contains" else f"{text}%"
        if node.op == "not_null":
            return node.column, "<>", ""
        word = self._WORDS.get(node.op)
        return (node.column, word, cast(JsonValue, node.value)) if word else None


class TableFile(Reader):
    """CSV, Excel and PDF tables, also a CSV file in a ZIP. Only the rows that fit are kept."""

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__(settings, http)
        self._memory = Memory(900.0)
        self._files = Memory(1800.0)
        self._read_from: dict[str, str] = {}
        self._loading: dict[str, asyncio.Task[list[_File]]] = {}
        self._making: dict[str, asyncio.Lock] = {}

    async def _loaded(
        self, name: str, fetch: Callable[[], Coroutine[Any, Any, list[_File]]]
    ) -> list[_File]:
        """A file goes on loading when the question that asked for it stops waiting."""
        task = self._loading.get(name)
        if task is None:

            def ended(done: asyncio.Task[list[_File]]) -> None:
                self._loading.pop(name, None)
                if not done.cancelled():
                    done.exception()  # nobody may be there to hear it

            task = asyncio.create_task(self._files.remember(name, fetch))
            self._loading[name] = task
            task.add_done_callback(ended)
        return await asyncio.shield(task)

    async def _addresses(self, entry: Directory) -> tuple[str, ...]:
        """The files to read. A page can name them when every edition has a new address."""
        if entry.file_request:
            return (await self._made_file(entry, entry.file_request),)
        if entry.box_files:
            return await self._box_files(entry, entry.box_files)
        if entry.newest_file is None:
            return (entry.base, *entry.more_files)
        page = await self._get(entry, entry.base)
        wanted = re.compile(entry.newest_file.link)
        dated: list[tuple[date, str]] = []
        for link in _soup(page).select("a[href]"):
            url = urljoin(page.url, str(link["href"]).strip())
            if not (found := wanted.search(url)):
                continue
            words = " ".join(link.get_text(" ").split())
            if not re.search(entry.newest_file.text or "", words):
                continue
            layout = entry.newest_file.date
            if layout is None:
                dated.append((date.min, url))
            elif day := read_day(unquote(found[1]), layout):
                dated.append((day, url))
        if not dated:
            raise UpstreamError(
                f"The page of {entry.name} links to no file like the ones it had before. The "
                "layout changed, or this is a block page."
            )
        # Of links without a date the first one counts.
        latest = sorted(dict.fromkeys(dated), key=lambda held: held[0], reverse=True)
        return tuple(_on_known_host(url, entry) for _, url in latest[: entry.newest_file.count])

    async def _box_files(self, entry: Directory, wanted: str) -> tuple[str, ...]:
        """Files of a public Box folder. A file gets another number each time it is replaced."""
        found: dict[str, str] = {}
        number = pages = 1
        while number <= pages:
            page = await self._get(entry, entry.base, {"page": number} if number > 1 else None)
            folder = _box_folder(page.text, entry)
            for item in folder["items"]:
                name, key = str(item.get("name")), str(item.get("typedID"))
                if re.search(wanted, name) and re.fullmatch(r"f_\d+", key):
                    found[name] = key
            count = folder.get("pageCount")
            pages = min(count, _MOST_BOX_PAGES) if isinstance(count, int) else 1
            number += 1
            if number <= pages:
                await asyncio.sleep(PAGE_SECONDS)
        if not found:
            raise UpstreamError(
                f"The folder of {entry.name} has no file like the ones it had before. This is not "
                "evidence that no company fits."
            )
        share = urlsplit(entry.base).path.removeprefix("/s/").split("/")[0]
        address = f"https://{entry.host}/index.php?rm=box_download_shared_file&shared_name={share}"
        return tuple(f"{address}&file_id={found[name]}" for name in sorted(found))

    async def _made_file(self, entry: Directory, asked: FileRequest) -> str:
        """Let the site make the file. The reply says where it is, for a while."""
        form: dict[str, Any] = {
            name: value if isinstance(value, str) else list(value)
            for name, value in asked.form.items()
        }
        if asked.page_form:
            page = await self._get(entry, entry.base)
            form = _form_values(page, asked.page_form, entry) | form
            await asyncio.sleep(PAGE_SECONDS)
        result = await self._posted(entry, form)
        path: JsonValue | None = None
        if asked.find and asked.then:
            found = re.search(asked.find, result.text)
            path = asked.then.replace("{}", quote(found[1], safe="")) if found else None
        elif asked.path:
            with suppress(UpstreamError, ValueError):
                path = dig(result.json(), asked.path)
        if not isinstance(path, str) or not path.strip():
            raise UpstreamError(
                f"{entry.name} made no file, or its reply changed. This is not evidence that no "
                "company fits."
            )
        # Some sites on Windows write the address with back slashes.
        return _on_known_host(urljoin(result.url, path.strip().replace("\\", "/")), entry)

    async def _posted(self, entry: Directory, form: Mapping[str, Any]) -> HttpResult:
        with _same_site(entry):
            result = await self._http.request(
                "POST",
                entry.base,
                allowed_hosts=_hosts(entry),
                form_body=form,
                timeout_seconds=_MAKE_FILE_SECONDS,
                max_bytes=entry.max_megabytes * 1_000_000,
            )
        succeed(result, entry)
        return result

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        region = asked.place.region if asked.place and asked.place.country == "US" else None
        one_state = entry.state_file and region and entry.state_file.replace("{region}", region)
        name = f"{entry.id} {region}" if one_state else entry.id

        async def fetch() -> list[_File]:
            if entry.file_request is None:
                return await download()
            # A site keeps the last form and the last file of a visitor. The next list of the site
            # waits until this file is here, or one list would get the file of the other.
            async with self._making.setdefault(entry.host, asyncio.Lock()):
                return await download()

        async def download() -> list[_File]:
            if entry.file_request and entry.file_request.sends_the_file:
                reply = await self._posted(entry, dict(entry.file_request.form))
                self._read_from[name] = entry.base
                return await asyncio.to_thread(_kept_tables, reply.content, entry)
            held: list[_File] = []
            addresses = (one_state,) if one_state else await self._addresses(entry)
            for n, url in enumerate(addresses):
                if n or entry.newest_file or entry.file_request or entry.box_files:
                    # Windows servers name a file otherwise in its first two seconds.
                    await asyncio.sleep(PAGE_SECONDS * (2 if entry.file_request else 1))
                file = await read_file(
                    self._http,
                    self._settings,
                    provider=entry.name,
                    url=url,
                    allowed_hosts=_hosts(entry),
                    max_bytes=entry.max_megabytes * 1_000_000,
                    whole=True,
                )
                held += await asyncio.to_thread(_kept_tables, file.content, entry)
                if n == 0:
                    self._read_from[name] = file.source_url
            return held

        async def load() -> tuple[list[Row], int, int | None, str]:
            # The next question about this file needs no second download.
            files = await self._loaded(name, fetch)
            _keep_light(self._files, _MOST_FILE_BYTES)
            found = await asyncio.to_thread(_fitting_lines, files, entry, asked)
            return *found, self._read_from.get(name, entry.base)

        rows, total, people, url = await self._memory.remember(f"{entry.id} {asked!r}", load)
        _keep_newest(self._memory, _MOST_QUESTIONS_KEPT)
        offset = _start(token)
        if offset >= len(rows) and total > len(rows):
            raise InvalidOptions(
                f"{entry.name} has {total:,} fitting rows, and {len(rows):,} are kept for one "
                "question. Add a place or an industry."
            )
        return _offset_batch(
            rows[offset : offset + want], offset, want, total, url=url, people=people
        )


def _form_values(page: HttpResult, selector: str, entry: Directory) -> dict[str, Any]:
    """What a form holds before anyone fills it in, hidden fields and first choices included."""
    form = _soup(page).select_one(selector)
    if form is None:
        raise UpstreamError(
            f"The page of {entry.name} has no form like the one it had before. The layout changed, "
            "or this is a block page."
        )
    values: dict[str, Any] = {}
    for field_ in form.select("input[name]"):
        kind = str(field_.get("type") or "text").lower()
        ticked = kind not in ("checkbox", "radio") or field_.has_attr("checked")
        if kind not in ("submit", "button", "image", "reset", "file") and ticked:
            values[str(field_["name"])] = str(field_.get("value") or "")
    for choice in form.select("select[name]:not([multiple])"):
        option = choice.select_one("option[selected]") or choice.select_one("option")
        if option is not None:
            given = option.get("value")
            values[str(choice["name"])] = option.get_text() if given is None else str(given)
    return values


def _box_folder(text: str, entry: Directory) -> dict[str, Any]:
    """What a Box page says about its folder. The list is in a script of the page."""
    _, found, script = text.partition("Box.postStreamData =")
    try:
        parts = json.JSONDecoder().raw_decode(script.lstrip())[0] if found else {}
    except ValueError:
        parts = {}
    for part in parts.values() if isinstance(parts, dict) else ():
        if isinstance(part, dict) and isinstance(items := part.get("items"), list):
            return {**part, "items": [item for item in items if isinstance(item, dict)]}
    raise UpstreamError(
        f"The page of {entry.name} is not the Box folder it was before. The layout changed, or "
        "this is a block page."
    )


def _on_known_host(url: str, entry: Directory) -> str:
    url = url.partition("#")[0]
    if urlsplit(url).scheme != "https" or urlsplit(url).hostname not in _hosts(entry):
        raise UpstreamError(
            f"{entry.name} moved its file to {urlsplit(url).hostname}, which is not known yet"
        )
    return url


def _hosts(entry: Directory) -> tuple[str, ...]:
    moved = entry.file_host or (_BOX_FILES if entry.box_files else None)
    return (entry.host, *([moved] if moved else ()))


def _keep_light(memory: Memory, most: int) -> None:
    """Drop the oldest files until the others fit into this many bytes. One file always stays."""
    sizes = {name: sum(len(f.content) for f in held) for name, (_, held) in memory._kept.items()}
    for name in [*sizes][:-1]:
        if sum(sizes.values()) <= most:
            break
        memory._kept.pop(name)
        sizes.pop(name)


def _keep_newest(memory: Memory, most: int) -> None:
    while len(memory._kept) > most:
        memory._kept.pop(next(iter(memory._kept)))


@dataclass(frozen=True)
class _File:
    """The text of one table. Excel and PDF files are turned into it once, when they arrive."""

    content: bytes
    delimiter: str = ","
    encoding: str = "utf-8"
    quotes: bool = True
    # The columns, once the file holds nothing but the ones that are used.
    names: tuple[str, ...] = ()

    def lines(self) -> Iterator[list[str]]:
        text = io.TextIOWrapper(
            io.BytesIO(self.content), self.encoding, errors="replace", newline=""
        )
        # Without a sign for quotes every sign is a letter.
        quote = '"' if self.quotes else None
        yield from csv.reader(text, delimiter=self.delimiter, quotechar=quote)


def _kept_tables(content: bytes, entry: Directory) -> list[_File]:
    """The tables of a file. A large one keeps only the columns in use, so that it takes less
    memory and the next question reads less."""
    files = _as_tables(content, entry)
    for file in files:
        # Another file fails here, so it is not kept and the next question asks again.
        next(_table_rows(file, entry), None)
    return [_narrowed(f, entry) if len(f.content) > _LARGE_FILE else f for f in files]


def _narrowed(file: _File, entry: Directory) -> _File:
    names = tuple(name for name in entry.sources if name != ROWS_OF_COMPANY)
    held = io.BytesIO()
    text = io.TextIOWrapper(held, "utf-8", newline="")
    write = csv.writer(text).writerow
    for row in _table_rows(file, entry):
        write([row.get(name, "") for name in names])
    text.flush()
    return _File(held.getvalue(), names=names)


def _as_tables(content: bytes, entry: Directory) -> list[_File]:
    """The table of a file, or each sheet of it when the entry wants them all."""
    if entry.pdf:
        return [_File(_pdf_as_csv(content, entry))]
    if content.startswith(_OLD_OFFICE):
        try:
            return [_File(_as_csv(rows)) for rows in _old_excel(content, entry)]
        except (struct.error, IndexError, KeyError, ValueError, OverflowError) as exc:
            raise UpstreamError(f"{entry.name} sent an Excel file that could not be read") from exc
    if entry.text_rows:
        return [_File(_as_csv(_text_table(content, entry, entry.text_rows)))]
    if b"<kml" in content[:2000]:
        return [_File(_as_csv(_map_table(content, entry)))]
    if not content.startswith(b"PK"):
        _refuse_block_page(content, entry)
        return [_plain_file(content, entry)]
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = [info for info in archive.infolist() if not info.is_dir()]
            if sum(info.file_size for info in names) > _MOST_UNPACKED_BYTES:
                raise UpstreamError(f"{entry.name} sent a file that is too large to unpack")
            if any(info.filename == "[Content_Types].xml" for info in names):
                book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
                return [
                    _File(
                        _as_csv(
                            ["" if cell is None else str(cell) for cell in row]
                            for row in sheet.iter_rows(values_only=True)
                        )
                    )
                    for sheet in _wanted([(s.title, s) for s in book.worksheets], entry)
                ]
            if entry.in_zip:
                names = [i for i in names if re.search(entry.in_zip, i.filename)]
            maps = [i for i in names if i.filename.lower().endswith(".kml")]
            if maps:
                return [_File(_as_csv(_map_table(archive.read(maps[0]), entry)))]
            tables = [i for i in names if i.filename.lower().endswith(".csv")]
            # A text beside a table is about it, such as its license.
            tables = tables or [i for i in names if i.filename.lower().endswith(".txt")]
            if len(tables) != 1:
                raise UpstreamError(f"{entry.name} sent a ZIP file with {len(tables)} tables")
            table = archive.read(tables[0])
            return [_plain_file(table, entry)]
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, KeyError, RuntimeError) as exc:
        raise UpstreamError(f"{entry.name} sent a file that could not be unpacked") from exc


def _plain_file(content: bytes, entry: Directory) -> _File:
    # Some databases write a backslash before each apostrophe, as in Joe\'s Garage.
    content = content.replace(b"\\'", b"'")
    return _File(content, entry.delimiter, entry.encoding, entry.quotes)


_BLOCKS = ("br", "p", "li", "tr", "div", "h1", "h2", "h3", "h4", "h5", "h6")


def _lines(text: str, *, page: bool) -> list[str]:
    """The lines of a text or a web page, with single spaces and without blank ones."""
    if page:
        soup = _markup(text)
        for tag in soup(["script", "style"]):
            tag.decompose()
        for tag in soup(_BLOCKS):
            tag.insert_after("\n") if tag.name == "br" else tag.append("\n")
        text = soup.get_text(" ")
    lines = (" ".join(line.split()) for line in text.splitlines())
    return [line for line in lines if line]


def _text_table(content: bytes, entry: Directory, rules: TextRows) -> list[list[str]]:
    encoding = entry.encoding or "utf-8-sig"
    text = content.decode(encoding, "replace")
    text = "\n".join(_lines(text, page=text.lstrip()[:1] == "<"))
    found = [*re.finditer(rules.row, text, re.MULTILINE)]
    marks = len(re.findall(rules.mark, text, re.MULTILINE))
    if not found:
        raise _not_the_file(entry)
    if marks != len(found):
        raise UpstreamError(
            f"{entry.name} has {marks} companies in its text and {len(found)} could be read. Its "
            "layout changed, so its rows were not used."
        )
    names = [*found[0].re.groupindex]
    return [names, *([one[name] or "" for name in names] for one in found)]


_MAP_FIELDS = ("name", "description", "address", "phoneNumber")


def _map_table(content: bytes, entry: Directory) -> list[list[str]]:
    """The places of a map file, such as one of Google My Maps, with the folder they are in."""
    try:
        root = SafeXml.fromstring(content)
    except (ParseError, DefusedXmlException, ValueError) as exc:
        raise _not_the_file(entry) from exc

    def tag(node: Any) -> str:
        return str(node.tag).rpartition("}")[2]

    def words(text: str | None) -> str:
        return " | ".join(_lines(text or "", page="<" in (text or "")))

    rows: list[dict[str, str]] = []
    waiting: list[tuple[Any, str]] = [(root, "")]
    while waiting:
        node, folder = waiting.pop(0)
        if tag(node) != "Placemark":
            named = next((words(child.text) for child in node if tag(child) == "name"), "")
            here = named if tag(node) == "Folder" else folder
            waiting += [(child, here) for child in node if tag(child) in _MAP_PARTS]
            continue
        row = {tag(child): words(child.text) for child in node if tag(child) in _MAP_FIELDS}
        row["folder"] = folder
        for item in node.iter():
            if tag(item) == "Data":
                value = next((words(child.text) for child in item if tag(child) == "value"), "")
                row.setdefault(str(item.get("name") or ""), value)
            elif tag(item) == "SimpleData":
                row.setdefault(str(item.get("name") or ""), words(item.text))
        rows.append(row)
    names = [*dict.fromkeys(name for row in rows for name in row if name)]
    if not rows:
        raise _not_the_file(entry)
    return [names, *([row.get(name, "") for name in names] for row in rows)]


_MAP_PARTS = frozenset(("kml", "Document", "Folder", "Placemark"))


def _as_csv(rows: Iterable[Sequence[str]]) -> bytes:
    text = io.StringIO()
    csv.writer(text).writerows(rows)
    return text.getvalue().encode()


def _not_the_file(entry: Directory) -> UpstreamError:
    return UpstreamError(
        f"{entry.name} sent something that is not its file, such as a block page. This is not "
        "evidence that no company fits."
    )


def _refuse_block_page(content: bytes, entry: Directory) -> None:
    if content[:200].lstrip(b"\xef\xbb\xbf \t\r\n")[:1] in (b"", b"<", b"{", b"["):
        raise _not_the_file(entry)


_OLD_OFFICE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_NO_SECTOR = 0xFFFFFFFA


def _wanted(sheets: Sequence[tuple[str, T]], entry: Directory) -> list[T]:
    """The first sheet, all of them or the one that the entry names."""
    if entry.sheet is None:
        return [sheet for _, sheet in sheets[: None if entry.every_sheet else 1]]
    held = [sheet for name, sheet in sheets if name.strip() == entry.sheet.strip()]
    if not held:
        there = ", ".join(name for name, _ in sheets[:5])
        raise UpstreamError(f"{entry.name} no longer has the sheet {entry.sheet!r}. It has {there}")
    return held


def _old_excel(content: bytes, entry: Directory) -> list[list[list[str]]]:
    """The sheets of an Excel file from before 2007 that the entry wants."""
    records = list(_excel_records(_workbook_stream(content)))
    texts: list[str] = []
    sheets: list[tuple[str, int]] = []
    styles: list[int] = []
    layouts: dict[int, str] = {}
    since_1904 = False
    version = struct.unpack_from("<H", records[0][2])[0]
    if records[0][1] != 0x0809 or version not in (0x0500, 0x0600):
        raise ValueError("The file is older than Excel 5")

    def one_text(body: bytes, at: int) -> str:
        if version == 0x0600:
            return _ExcelText([body], at).read()
        size = struct.unpack_from("<H", body, at)[0]
        return body[at + 2 : at + 2 + size].decode("cp1252", "replace")

    for number, (_, kind, body) in enumerate(records):
        if kind == 0x002F:
            raise ValueError("The file needs a password")
        if kind == 0x0085 and body[4] == 0 and body[5] == 0:
            if version == 0x0600:
                wide = bool(body[7] & 1)
                title = body[8 : 8 + body[6] * (2 if wide else 1)]
                name = title.decode("utf-16-le" if wide else "latin-1", "replace")
            else:
                name = body[7 : 7 + body[6]].decode("cp1252", "replace")
            sheets.append((name, struct.unpack_from("<I", body)[0]))
        elif kind == 0x0022:
            since_1904 = body[0] == 1
        elif kind == 0x00E0:
            styles.append(struct.unpack_from("<H", body, 2)[0])
        elif kind == 0x041E:
            code = struct.unpack_from("<H", body)[0]
            layouts[code] = (
                one_text(body, 2) if version == 0x0600 else body[3:].decode("cp1252", "replace")
            )
        elif kind == 0x00FC:
            pieces = [body]
            for _, following, more in records[number + 1 :]:
                if following != 0x003C:
                    break
                pieces.append(more)
            held = _ExcelText(pieces, 8)
            texts = [held.read() for _ in range(struct.unpack_from("<I", body, 4)[0])]
        elif kind == 0x000A:
            break
    dated = [_is_day(code, layouts.get(code, "")) for code in styles]

    def shown(value: float, style: int) -> str:
        if dated[style] and value > 0:
            zero = datetime(1904, 1, 1) if since_1904 else datetime(1899, 12, 30)
            return str(zero + timedelta(days=round(value * 86400) / 86400))
        return str(int(value)) if value == int(value) else repr(value)

    places = {at: n for n, (at, _, _) in enumerate(records)}
    return [
        _old_sheet(records[places[at] :], texts, shown, one_text) for at in _wanted(sheets, entry)
    ]


def _old_sheet(
    records: Sequence[tuple[int, int, bytes]],
    texts: Sequence[str],
    shown: Callable[[float, int], str],
    one_text: Callable[[bytes, int], str],
) -> list[list[str]]:
    cells: dict[tuple[int, int], str] = {}
    waiting: tuple[int, int] | None = None
    depth = 0
    for _, kind, body in records:
        # A chart inside the sheet has a beginning and an end of its own.
        depth += (kind == 0x0809) - (kind == 0x000A)
        if depth == 0:
            break
        if kind == 0x0207 and waiting:
            cells[waiting], waiting = one_text(body, 0), None
        if depth > 1 or kind not in (0x00FD, 0x0204, 0x00D6, 0x0203, 0x027E, 0x00BD, 0x0006):
            continue
        row, column, style = struct.unpack_from("<HHH", body)
        if kind == 0x00FD:
            cells[row, column] = texts[struct.unpack_from("<I", body, 6)[0]]
        elif kind in (0x0204, 0x00D6):
            cells[row, column] = one_text(body, 6)
        elif kind == 0x0203:
            cells[row, column] = shown(struct.unpack_from("<d", body, 6)[0], style)
        elif kind == 0x027E:
            cells[row, column] = shown(_short_number(body, 6), style)
        elif kind == 0x00BD:
            for n, at in enumerate(range(4, len(body) - 2, 6)):
                style = struct.unpack_from("<H", body, at)[0]
                cells[row, column + n] = shown(_short_number(body, at + 2), style)
        elif body[12:14] != b"\xff\xff":
            cells[row, column] = shown(struct.unpack_from("<d", body, 6)[0], style)
        elif body[6] == 0:
            waiting = (row, column)
    rows, columns = (max((place[n] for place in cells), default=-1) + 1 for n in (0, 1))
    # Some programs end each text with a zero byte.
    return [
        [cells.get((row, column), "").rstrip("\0") for column in range(columns)]
        for row in range(rows)
    ]


def _workbook_stream(content: bytes) -> bytes:
    """The workbook inside an old Office file, which is a small file system of its own."""
    size, small = (1 << power for power in struct.unpack_from("<HH", content, 30))
    first, _, limit, small_first = struct.unpack_from("<IIII", content, 48)
    more = struct.unpack_from("<I", content, 68)[0]

    def sector(number: int) -> bytes:
        return content[(number + 1) * size : (number + 2) * size]

    def table(data: bytes) -> tuple[int, ...]:
        return struct.unpack(f"<{len(data) // 4}I", data[: len(data) // 4 * 4])

    parts = [*struct.unpack_from("<109I", content, 76)]
    while more < _NO_SECTOR and len(parts) * size < len(content) + 109 * size:
        held = table(sector(more))
        parts, more = [*parts, *held[:-1]], held[-1]
    links = [n for part in parts if part < _NO_SECTOR for n in table(sector(part))]

    def chain(number: int, after: Sequence[int], piece: Callable[[int], bytes]) -> bytes:
        found, seen = [], set()
        while number < _NO_SECTOR:
            if number in seen:
                raise ValueError("The file runs in a circle")
            seen.add(number)
            found.append(piece(number))
            number = after[number]
        return b"".join(found)

    folder = chain(first, links, sector)
    files: dict[str, tuple[int, int]] = {}
    root = _NO_SECTOR
    for at in range(0, len(folder), 128):
        length, kind = struct.unpack_from("<HB", folder, at + 64)
        begin, total = struct.unpack_from("<II", folder, at + 116)
        files[folder[at : at + max(0, length - 2)].decode("utf-16-le", "replace")] = begin, total
        root = begin if kind == 5 else root
    begin, total = files.get("Workbook") or files["Book"]
    if total >= limit:
        return chain(begin, links, sector)[:total]
    held_small = chain(root, links, sector)
    after = table(chain(small_first, links, sector))
    return chain(begin, after, lambda n: held_small[n * small : (n + 1) * small])[:total]


def _excel_records(stream: bytes) -> Iterator[tuple[int, int, bytes]]:
    at = 0
    while at + 4 <= len(stream):
        kind, length = struct.unpack_from("<HH", stream, at)
        yield at, kind, stream[at + 4 : at + 4 + length]
        at += 4 + length


def _short_number(body: bytes, at: int) -> float:
    held = struct.unpack_from("<I", body, at)[0]
    if held & 2:
        value = float(struct.unpack_from("<i", body, at)[0] >> 2)
    else:
        value = struct.unpack("<d", struct.pack("<Q", (held & 0xFFFFFFFC) << 32))[0]
    return value / 100 if held & 1 else value


def _is_day(code: int, layout: str) -> bool:
    plain = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", layout).lower()
    return 14 <= code <= 22 or (bool(plain) and bool(re.search(r"[dy]", plain)))


class _ExcelText:
    """Texts that follow each other, also when a record ends in the middle of one."""

    def __init__(self, pieces: list[bytes], at: int) -> None:
        self._pieces, self._piece, self._at = pieces, 0, at

    def _take(self, size: int) -> bytes:
        found = b""
        while len(found) < size:
            held = self._pieces[self._piece]
            part = held[self._at : self._at + size - len(found)]
            found, self._at = found + part, self._at + len(part)
            if len(found) < size:
                self._piece, self._at = self._piece + 1, 0
        return found

    def read(self) -> str:
        length, flags = struct.unpack("<HB", self._take(3))
        styled = struct.unpack("<H", self._take(2))[0] if flags & 8 else 0
        extra = struct.unpack("<I", self._take(4))[0] if flags & 4 else 0
        text, wide = "", flags & 1
        while length:
            if self._at >= len(self._pieces[self._piece]):
                self._piece, self._at = self._piece + 1, 0
                # The rest of a text says again if its letters take one byte or two.
                wide = self._take(1)[0] & 1
            room = (len(self._pieces[self._piece]) - self._at) >> wide
            count = min(length, room)
            text += self._take(count << wide).decode("utf-16-le" if wide else "latin-1", "replace")
            length -= count
        self._take(4 * styled + extra)
        return text


def _heading(text: str, wanted: Sequence[str]) -> str:
    """The name of a column. A name over two lines has a blank for the line break."""
    name = text.strip()
    return name if name in wanted else " ".join(name.split())


def _table_rows(file: _File, entry: Directory) -> Iterator[Row]:
    """The rows of one file, with the columns that the entry uses."""
    lines = file.lines()
    header = list(file.names or entry.header)
    if not header:
        # NAME@lines reads the column NAME. A PDF has a column of its own for it.
        plain = [name if entry.pdf else name.removesuffix("@lines") for name in entry.sources]
        wanted = [name for name in dict.fromkeys(plain) if name != ROWS_OF_COMPANY]
        missing = wanted
        # Excel files often have a title above the names of the columns.
        for line in islice(lines, 15):
            names = [_heading(name, wanted) for name in line]
            lost = [name for name in wanted if name not in names]
            if not header or len(lost) < len(missing):
                header, missing = names, lost
            if not lost:
                break
        if missing:
            raise UpstreamError(
                f"{entry.name} sent a file without the column {missing[0]!r}. The layout changed, "
                "or this is not the file."
            )
    used = [(at, name) for at, name in enumerate(header) if name in entry.sources]
    ready = entry.pdf or file.names
    split = [
        (at, f"{name}@lines")
        for at, name in enumerate(header)
        if not ready and f"{name}@lines" in entry.sources
    ]
    last, widest = max(at for at, _ in (*used, *split)), 0
    try:
        for line in lines:
            size = len(line)
            widest = max(widest, size)
            row: Row = {
                name: " ".join(line[at].split()) for at, name in used if at < size and line[at]
            }
            for at, name in split:
                pieces = [" ".join(p.split()) for p in line[at].splitlines()] if at < size else []
                if text := " | ".join(piece for piece in pieces if piece):
                    row[name] = text
            if row:
                yield row
    except csv.Error as exc:
        raise UpstreamError(f"{entry.name} sent a file that could not be read") from exc
    if entry.header and not file.names and widest <= last:
        # Without a line of names only the width of the lines tells a table from other text.
        raise _not_the_file(entry)


def _fitting_lines(
    files: Sequence[_File], entry: Directory, asked: Question
) -> tuple[list[Row], int, int | None]:
    parts = table_parts(entry, asked)
    companies = parts.pop("companies", None)
    rows: list[Row] = []
    total = people = 0
    # With several rows for one company, every key and the place of its first row.
    at: dict[tuple[str, ...], int] = {}
    persons: set[tuple[str, ...]] = set()
    every = (row for file in files for row in _table_rows(file, entry))
    fitting: Iterable[Row] = (r for r in every if all(holds(node, r) for node in parts.values()))
    current = table_parts(entry, Question(today=asked.today)).get("active")
    if asked.key and entry.repeats and current:
        # Ended rows of a company do not mix with its current ones.
        found = list(fitting)
        fitting = [row for row in found if holds(current, row)] or found
    for number, row in enumerate(fitting):
        cells = [plain_text(row.get(column.source[0])) for column in entry.key_column]
        key = tuple(cell or f"no key on line {number}" for cell in cells)
        if companies and not holds(companies, row):
            people += not (entry.repeats and key in persons)
            persons.add(key)
            continue
        held: Row = {name: row.get(name) for name in entry.sources}
        if entry.repeats and key in at:
            if at[key] < len(rows):
                _join_rows(rows[at[key]], held)
            continue
        at[key] = total
        total += 1
        if len(rows) < _MOST_ROWS_KEPT:
            rows.append(held | ({ROWS_OF_COMPANY: 1} if entry.repeats else {}))
    return rows, total, people if companies else None


def _one_row_each(rows: Iterable[Row], entry: Directory) -> list[Row]:
    """The rows of a web list, with one for each company. Rows without a key stay as they are."""
    held: list[Row] = []
    known: dict[tuple[str, ...], Row] = {}
    for row in rows:
        cells = [plain_text(_one_cell(row.get(c.source[0]))) for c in entry.key_column]
        key = tuple(" ".join((cell or "").split()).casefold() for cell in cells)
        if all(key) and key in known:
            _join_rows(known[key], row)
            continue
        held.append(row)
        known[key] = row
    return held


def _one_cell(value: JsonValue | None) -> JsonValue | None:
    return next(iter(value), None) if isinstance(value, list) else value


def _join_rows(first: Row, other: Row) -> None:
    """One company that has several rows. A column with different values keeps all of them."""
    for name, value in other.items():
        if name == ROWS_OF_COMPANY:
            first[name] = cast(int, first[name]) + 1
        elif value not in (None, "", first.get(name)):
            held = first.get(name)
            known = held if isinstance(held, list) else [held] if held else []
            given = value if isinstance(value, list) else [value]
            new = [cell for cell in given if cell not in known]
            if new:
                first[name] = [*known, *new] if known or len(new) > 1 else new[0]


# ------------------------------------------------------------------------------- PDF tables

_MOST_PDF_PAGES = 2000
_HEADER_LINES = 8
_PAGE_NUMBER = re.compile(r"(?i)(page:? ?)\d+( ?(of|/) ?\d+)?|\d+ ?(of|/) ?\d+")


@dataclass(frozen=True)
class _Run:
    """Letters that a PDF draws side by side, with the place of each word in them."""

    y: float
    size: float
    words: tuple[tuple[float, float, str], ...]

    @property
    def x0(self) -> float:
        return self.words[0][0]

    @property
    def x1(self) -> float:
        return self.words[-1][1]


@dataclass
class _Line:
    """Everything on one height of a page, by column once the columns are known."""

    y: float
    size: float
    runs: list[_Run]
    cells: dict[int, str] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return " ".join(w[2] for run in self.runs for w in run.words)


@dataclass
class _Sheet:
    """One page: its lines from top to bottom, and the lines and boxes that are drawn on it."""

    lines: list[_Line]
    # Height, left end and right end of each level line. Place, low end and high end of the others.
    rules: list[tuple[float, float, float]]
    uprights: list[tuple[float, float, float]]
    # The lines of each printed header, and the left and right end of every name in it.
    headers: list[tuple[int, int]] = field(default_factory=list)
    names: list[tuple[float, float]] = field(default_factory=list)
    edges: list[float] = field(default_factory=list)


# It prints pages about fonts that hold no letters a table needs.
logging.getLogger("pypdf").setLevel(logging.ERROR)

# Signs in a PDF that end a path, and that make it the edge of what is drawn next.
_PATH_ENDS = frozenset((b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"n"))
_CUTS = frozenset((b"W", b"W*"))
# Points between the left ends of two pages that are put side by side.
_BESIDE = 2000.0


class _Drawing:
    """The letters and lines of one PDF page, placed as a reader sees them."""

    def __init__(self, page: Any) -> None:
        self.runs: list[_Run] = []
        self.rules: list[tuple[float, float, float]] = []
        self.uprights: list[tuple[float, float, float]] = []
        # Letters with a place on the page, and signs of a font that names no letters.
        self.seen = self.blind = 0
        self._letters: list[tuple[float, float, str]] = []
        self._at: tuple[float, float] | None = None
        self._fresh = False
        self._size = 1.0
        box, turn = page.mediabox, int(page.rotation or 0) % 360
        start = {
            90: (0, -1, 1, 0, 0, float(box.right)),
            180: (-1, 0, 0, -1, float(box.right), float(box.top)),
            270: (0, 1, -1, 0, float(box.top), 0),
        }.get(turn, (1, 0, 0, 1, 0, 0))
        contents = page.get("/Contents")
        if contents is not None:
            fonts = page._layout_mode_fonts()
            self._draw(contents.get_object(), page.pdf, fonts, page.get("/Resources"), start, 0)
        self._end_run()

    def _draw(
        self, stream: Any, pdf: Any, fonts: dict[str, Any], held: Any, start: Any, depth: int
    ) -> None:
        now: dict[str, Any] = {"m": start, "Tc": 0.0, "Tw": 0.0, "Tz": 100.0, "Ts": 0.0, "TL": 0.0}
        now |= {"font": None, "size": 0.0, "low": -math.inf, "high": math.inf}
        # The path that is being drawn: the heights in it, and whether it cuts what comes after.
        heights: list[float] = []
        cuts = False
        kept: list[dict[str, Any]] = []
        text = line = _times((1, 0, 0, 1, 0, 0), (1, 0, 0, 1, 0, 0))
        pen: tuple[float, float] | None = None
        for given, op in ContentStream(stream, pdf, "bytes").operations:
            if op == b"q":
                kept.append(dict(now))
            elif op == b"Q":
                now = kept.pop() if kept else now
            elif op == b"cm" and len(given) == 6:
                now["m"] = _times(given, now["m"])
            elif op in (b"Tc", b"Tw", b"Tz", b"Ts", b"TL") and given:
                now[op.decode()] = float(given[0])
            elif op == b"Tf" and len(given) == 2:
                now["font"], now["size"] = fonts.get(given[0]), float(given[1])
            elif op == b"BT":
                self._fresh = True
                text = line = (1, 0, 0, 1, 0, 0)
            elif op == b"Tm" and len(given) == 6:
                text = line = tuple(map(float, given))
            elif op in (b"Td", b"TD", b"T*", b"'", b'"'):
                if op == b'"' and len(given) == 3:
                    now["Tw"], now["Tc"] = float(given[0]), float(given[1])
                if op == b"TD":
                    now["TL"] = -float(given[1])
                step = given if op in (b"Td", b"TD") else (0, -now["TL"])
                text = line = _times((1, 0, 0, 1, *step), line)
                if op in (b"'", b'"') and given:
                    text = self._show([given[-1]], now, text)
            elif op in (b"Tj", b"TJ") and given:
                text = self._show(given[0] if op == b"TJ" else given, now, text)
            elif op in _CUTS:
                cuts = bool(heights)
            elif op in _PATH_ENDS:
                if cuts:
                    # Report tools keep the rows of all pages on each page and show one strip.
                    now["low"] = max(now["low"], min(heights))
                    now["high"] = min(now["high"], max(heights))
                heights, cuts = [], False
            elif op in (b"c", b"v", b"y"):
                points = zip(given[::2], given[1::2], strict=False)
                heights += [_point(now["m"], float(x), float(y))[1] for x, y in points]
            elif op == b"re" and len(given) == 4:
                x, y, width, height = map(float, given)
                corners = product((x, x + width), (y, y + height))
                heights += [_point(now["m"], *corner)[1] for corner in corners]
                for at in (y, y + height):
                    self._rule(_point(now["m"], x, at), _point(now["m"], x + width, at))
                for at in (x, x + width):
                    self._rule(_point(now["m"], at, y), _point(now["m"], at, y + height))
            elif op == b"m" and len(given) == 2:
                pen = _point(now["m"], *map(float, given))
                heights.append(pen[1])
            elif op == b"l" and len(given) == 2 and pen:
                end = _point(now["m"], *map(float, given))
                self._rule(pen, end)
                pen = end
                heights.append(end[1])
            elif op == b"Do" and given and depth < 5:
                self._form(given[0], pdf, fonts, held, now["m"], depth)

    def _form(
        self, name: Any, pdf: Any, fonts: dict[str, Any], held: Any, start: Any, depth: int
    ) -> None:
        """A piece of the page that is kept on its own."""
        forms = held.get_object().get("/XObject") if held is not None else None
        form = forms.get_object().get(name) if forms is not None else None
        form = form.get_object() if form is not None else None
        if form is None or form.get("/Subtype") != "/Form":
            return
        inner = form.get("/Resources")
        listed = inner.get_object().get("/Font") if inner is not None else None
        own = {
            key: Font.from_font_resource(font.get_object())
            for key, font in (listed.get_object().items() if listed is not None else ())
        }
        start = _times(form.get("/Matrix", (1, 0, 0, 1, 0, 0)), start)
        self._draw(form, pdf, fonts | own, inner if inner is not None else held, start, depth + 1)

    def _rule(self, one: tuple[float, float], other: tuple[float, float]) -> None:
        if abs(one[1] - other[1]) < 1 and abs(one[0] - other[0]) > 10:
            left, right = sorted((one[0], other[0]))
            self.rules.append((one[1], left, right))
        elif abs(one[0] - other[0]) < 1 and abs(one[1] - other[1]) > 3:
            low, high = sorted((one[1], other[1]))
            self.uprights.append((one[0], low, high))

    def _show(self, pieces: Any, now: dict[str, Any], text: Any) -> Any:
        font, size, wide = now["font"], now["size"], now["Tz"] / 100
        for piece in pieces:
            if not isinstance(piece, (str, bytes)):
                text = _times((1, 0, 0, 1, -float(piece) / 1000 * size * wide, 0), text)
                continue
            if font is None or not font.interpretable:
                # A bullet or a tick often has a font of its own. The page may not hold much of it.
                self.blind += len(piece)
                continue
            for letter, width, blank in _letters(piece, font):
                step = (width / 1000 * size + now["Tc"] + (now["Tw"] if blank else 0)) * wide
                place = _times(text, now["m"])
                across, up = place[0] * size, place[1] * size
                tall = (place[2] ** 2 + place[3] ** 2) ** 0.5 * abs(size)
                text = _times((1, 0, 0, 1, step, 0), text)
                # Text that runs up the side of a page is not part of a table.
                if across > 0 and abs(up) < abs(across) / 10 and tall > 0:
                    x, y = _point(_times((1, 0, 0, 1, 0, now["Ts"]), place), 0, 0)
                    self.seen += 1
                    if now["low"] - tall / 2 < y + tall / 4 < now["high"] + tall / 2:
                        self._add(letter, x, x + step * place[0], y, tall)
        return text

    def _add(self, letter: str, x0: float, x1: float, y: float, size: float) -> None:
        end = self._at
        beside = end and abs(end[1] - y) < size / 4 and -size / 2 < x0 - end[0] < size * 0.8
        if self._fresh and end and abs(x0 - end[0]) > size / 20:
            # Cells are often drawn one by one, and a long text can end right at the next cell.
            beside = False
        self._fresh = False
        if not beside:
            self._end_run()
        elif end and x0 - end[0] > size * 0.18:
            self._letters.append((end[0], x0, " "))
        self._size = size
        self._letters.append((x0, x1, letter))
        self._at = (x1, y)

    def _end_run(self) -> None:
        pieces: list[list[tuple[float, float, str]]] = []
        fresh = True
        for x0, x1, letter in self._letters:
            if not letter.strip():
                fresh = True
            elif not pieces or (fresh and x0 - pieces[-1][-1][1] > self._size * 0.8):
                # Some tables fill a cell with blanks up to the next one.
                pieces.append([(x0, x1, letter)])
                fresh = False
            elif fresh:
                pieces[-1].append((x0, x1, letter))
                fresh = False
            else:
                begin, _, held = pieces[-1][-1]
                pieces[-1][-1] = (begin, x1, held + letter)
        if self._at:
            self.runs += [_Run(self._at[1], self._size, tuple(words)) for words in pieces]
        self._letters, self._at = [], None


def _times(one: Any, other: Any) -> tuple[float, ...]:
    a, b, c, d, e, f = map(float, one)
    g, h, i, j, k, m = other
    across = (a * g + b * i, a * h + b * j, c * g + d * i, c * h + d * j)
    return *across, e * g + f * i + k, e * h + f * j + m


def _point(matrix: Any, x: float, y: float) -> tuple[float, float]:
    a, b, c, d, e, f = matrix
    return a * x + c * y + e, b * x + d * y + f


def _letters(piece: str | bytes, font: Any) -> Iterator[tuple[str, float, bool]]:
    """Each letter of a text in a PDF, its width, and whether word spacing applies to it."""
    codes: Iterable[tuple[str, str]]
    if isinstance(piece, str):
        codes = ((sign, sign) for sign in piece)
    elif isinstance(font.encoding, str):
        codes = ((sign, sign) for sign in piece.decode(font.encoding, "replace"))
    else:
        codes = ((chr(code), font.encoding.get(code, chr(code))) for code in piece)
    simple = not isinstance(font.encoding, str)
    for raw, sign in codes:
        width = font.space_width if raw == font.space_char else font.get_text_width(raw)
        letter = str(font.character_map.get(sign, sign))
        if "\ufb00" <= letter[:1] <= "\ufb06":
            letter = unicodedata.normalize("NFKC", letter)  # fi and fl printed as one letter
        if len(letter) > 2 and letter[0] == "/":
            # A font can hold a letter in other shapes, such as /a.alt and /period.round.
            letter = str(adobe_glyphs.get(letter.partition(".")[0], letter))
        yield letter, float(width), simple and raw == " "


def _on_top(line: _Line) -> bool:
    """Two different texts start at the same place. A bold letter is often one text drawn twice."""
    return any(
        abs(one.x0 - other.x0) < 1 and one.words[0][2] != other.words[0][2]
        for one, other in pairwise(line.runs)
    )


def _sheet(page: Any) -> _Sheet:
    drawing = _Drawing(page)
    if drawing.blind > 5 + drawing.seen * 0.01:
        raise ValueError("a font without letters")
    lines: list[_Line] = []
    for run in sorted(drawing.runs, key=lambda run: -run.y):
        if lines and lines[-1].y - run.y < min(run.size, lines[-1].size) * 0.3:
            lines[-1].runs.append(run)
        else:
            lines.append(_Line(run.y, run.size, [run]))
    for line in lines:
        line.runs.sort(key=lambda run: run.x0)
    return _Sheet(lines, drawing.rules, drawing.uprights)


def _refuse_overlap(sheets: Iterable[_Sheet]) -> None:
    """A title that was left under a new one does no harm. Rows under rows would join two firms."""
    for sheet in sheets:
        if sum(_on_top(line) for line in sheet.lines) > 2 + len(sheet.lines) * 0.1:
            raise ValueError("texts on top of each other")


def _bare(text: str) -> str:
    return re.sub(r"\s", "", text).casefold()


def _find_headers(sheet: _Sheet, names: Sequence[str]) -> None:
    """Every place where the page prints the names of the columns, over one line or several."""
    whole = sorted("".join(names))
    first = 0
    while first < len(sheet.lines):
        letters: list[str] = []
        for last in range(first, min(first + _HEADER_LINES, len(sheet.lines))):
            letters += _bare(sheet.lines[last].text)
            if len(letters) >= len(whole):
                break
        found = _header_names(sheet.lines[first : last + 1], names) if letters else None
        if found and sorted(letters) == whole:
            sheet.names = sheet.names or found
            sheet.headers.append((first, last))
            first = last
        first += 1


def _header_names(lines: Sequence[_Line], names: Sequence[str]) -> list[tuple[float, float]] | None:
    """Where each name stands, when these lines are the header and nothing else."""
    words = sorted(
        (word[0], word[1], -line.y, word[2])
        for line in lines
        for run in line.runs
        for word in run.words
    )
    # Words above each other belong to one name.
    groups: list[list[tuple[float, float, float, str]]] = []
    end = 0.0
    for word in words:
        if groups and word[0] < end - 0.5:
            groups[-1].append(word)
        else:
            groups.append([word])
        end = max(end, word[1]) if len(groups[-1]) > 1 else word[1]
    found, at = [], 0
    for name in names:
        held: list[tuple[float, float, float, str]] = []
        while at < len(groups):
            held += groups[at]
            at += 1
            text = _bare("".join(w[3] for w in sorted(held, key=lambda w: (w[2], w[0]))))
            if len(text) >= len(name):
                break
        else:
            text = ""
        if not held or text != name:
            return None
        found.append((min(w[0] for w in held), max(w[1] for w in held)))
    return found if at == len(groups) else None


def _body(sheet: _Sheet, skip: Sequence[re.Pattern[str]]) -> list[_Line]:
    """The lines of a page without its title, its headers, page numbers and known footers."""
    after = sheet.headers[0][1] + 1 if sheet.headers else 0
    return [
        line
        for n, line in enumerate(sheet.lines)
        if n >= after
        and not any(first <= n <= last for first, last in sheet.headers)
        and not _PAGE_NUMBER.fullmatch(line.text)
        and not any(rule.search(line.text) for rule in skip)
    ]


def _find_edges(
    sheets: Sequence[_Sheet], skip: Sequence[re.Pattern[str]], entry: Directory
) -> None:
    """The left end of every column on every page, from the white strips between the cells."""
    alike: list[list[_Sheet]] = []
    for sheet in sheets:
        same = alike and (
            not sheet.names
            or all(
                abs(a - c) < 3 and abs(b - d) < 3
                for (a, b), (c, d) in zip(sheet.names, alike[-1][0].names, strict=True)
            )
        )
        if same:
            alike[-1].append(sheet)
        elif sheet.names:
            alike.append([sheet])
    for group in alike:
        lines = [line for sheet in group for line in _body(sheet, skip)]
        runs = [run for line in lines for run in line.runs]
        whole = [(run.x0, run.x1) for run in runs]
        words = [(word[0], word[1]) for run in runs for word in run.words]
        edges = [float("-inf")]
        if drawn := _drawn_edges(group, lines):
            edges += drawn
        for (left, right), (begin, end) in [] if drawn else pairwise(group[0].names):
            between = (left + right) / 2, (begin + end) / 2
            # Two cells with one blank between them look like one text, so words come second.
            edge = _strip(whole, *between, edges[-1], first=True)
            edge = _strip(words, *between, edges[-1], first=False) if edge is None else edge
            if edge is None:
                raise _changed_pdf(
                    entry, "the cells of two columns run into each other. Give the left edges"
                )
            edges.append(edge)
        for sheet in group:
            sheet.edges = edges


def _drawn_edges(group: Sequence[_Sheet], lines: Sequence[_Line]) -> list[float] | None:
    """The upright lines between the columns, when the table is drawn with lines or boxes."""
    heights: dict[int, float] = {}
    for sheet in group:
        for x, low, high in sheet.uprights:
            heights[round(x)] = heights.get(round(x), 0.0) + high - low
    # Two boxes side by side, and a box that is filled and then cut out, count the same line often.
    needed = sum(line.size for line in lines) * 0.8
    tall = sorted(x for x in heights if sum(heights.get(x + n, 0.0) for n in (-1, 0, 1)) > needed)
    edges = []
    for (_, right), (begin, _) in pairwise(group[0].names):
        between = [x for x in tall if right - 2 <= x <= begin + 2]
        if not between or between[-1] - between[0] > 4:
            return None
        edges.append(float(between[-1]) - 1)
    return edges


def _check_places(sheets: Sequence[_Sheet], entry: Directory) -> None:
    """Cells stand under their own name. If not, the columns were told apart wrongly."""
    names = next(sheet.names for sheet in sheets if sheet.names)
    held, strange = [0] * len(names), [0] * len(names)
    for sheet in sheets:
        names = sheet.names or names
        for run in (run for line in sheet.lines if line.cells for run in line.runs):
            for own, group in groupby(run.words, key=lambda w: _column_at(w[0], sheet.edges)):
                words = [*group]
                x0, x1 = words[0][0], words[-1][1]
                away = [max(left - x1, x0 - right, 0.0) for left, right in names]
                held[own] += 1
                strange[own] += away[own] > 0 and min(away) == 0
    for n, count in enumerate(strange):
        if count > max(2, held[n] * 0.1):
            raise _changed_pdf(
                entry, f"cells of column {n + 1} stand under another name. Give the left edges"
            )


def _strip(
    texts: Sequence[tuple[float, float]], low: float, high: float, before: float, *, first: bool
) -> float | None:
    """The right end of a strip that no text crosses, with cells to its left.

    Between whole texts it is the first one. A later one stands behind the cells of the next column.
    Between words it is the widest one, because the words of a cell have small gaps too.
    """
    crossing = [0] * max(2, int(high - low) + 1)
    for x0, x1 in texts:
        for at in range(max(0, int(x0 - low)), min(len(crossing), int(x1 - low) + 1)):
            crossing[at] += 1
    # A long text can run into the next cell now and then.
    few = max(1, len(texts) * 0.01)
    ends = sorted(x1 for x0, x1 in texts if x0 >= before)
    strips = []
    for strip in _stretches(range(len(crossing)), lambda at: crossing[at] <= few):
        if cells := bisect_right(ends, low + strip[0] + 1):
            # A strip next to a stray word does not end a column that has cells.
            strips.append((cells >= few, -strip[0] if first else len(strip), strip))
    if not strips:
        return None
    best = max(strips)[2]
    least = min(crossing[at] for at in best)
    return low + max(_stretches(best, lambda at: crossing[at] == least), key=len)[-1]


def _stretches(places: Iterable[int], fits: Callable[[int], bool]) -> list[list[int]]:
    return [[*held] for free, held in groupby(places, key=fits) if free]


def _changed_pdf(entry: Directory, what: str) -> UpstreamError:
    return UpstreamError(
        f"{entry.name} sent a PDF that could not be read as the table that is known: {what}. The "
        "layout may have changed. This is not evidence that no company fits."
    )


def _fill_cells(line: _Line, edges: Sequence[float]) -> None:
    """Put each word in its column. A long text that runs into the next cell stays whole."""
    held: dict[int, list[str]] = {}
    for n, run in enumerate(line.runs):
        own = _column_at(run.x0, edges)
        after = line.runs[n + 1 :]
        covered = any(other.x0 < run.x1 - 1 for other in after)
        for x0, _, text in run.words:
            held.setdefault(own if covered else _column_at(x0, edges), []).append(text)
    line.cells = {column: " ".join(texts) for column, texts in held.items()}


def _column_at(x: float, edges: Sequence[float]) -> int:
    return max(0, sum(edge <= x + 1.5 for edge in edges) - 1)


def _pdf_sheets(content: bytes, entry: Directory) -> list[_Sheet]:
    if not content.startswith(b"%PDF-"):
        raise _not_the_file(entry)
    try:
        document = PdfReader(io.BytesIO(content), strict=False)
        if document.is_encrypted and not document.decrypt(""):
            raise _changed_pdf(entry, "it needs a password")
        if len(document.pages) > _MOST_PDF_PAGES:
            raise _changed_pdf(entry, f"it has {len(document.pages):,} pages")
        sheets = [sheet for page in document.pages if (sheet := _sheet(page)).lines]
        beside = isinstance(entry.pdf, PdfTable) and entry.pdf.beside
        if sheets and not beside:
            # An advertisement between the pages of the list may look as it likes.
            sheets = _of_this_list(sheets, entry)
        _refuse_overlap(sheets)
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise _changed_pdf(entry, "its text could not be taken out") from exc
    if not sheets:
        raise _changed_pdf(entry, "it holds pictures and no text")
    return _of_this_list(_side_by_side(sheets, entry), entry) if beside else sheets


def _of_this_list(sheets: list[_Sheet], entry: Directory) -> list[_Sheet]:
    if entry.pdf is None or not entry.pdf.on_pages:
        return sheets
    section = re.compile(entry.pdf.on_pages)
    held = [s for s in sheets if any(section.search(line.text) for line in s.lines)]
    if not held:
        raise _changed_pdf(entry, "no page belongs to this list")
    return held


def _side_by_side(sheets: Sequence[_Sheet], entry: Directory) -> list[_Sheet]:
    """Sheets that were printed on two pages each, put together again by the height of the lines."""
    half, odd = divmod(len(sheets), 2)
    if odd or not half:
        raise _changed_pdf(entry, "its pages do not make two halves")
    joined = []
    alone = lines = 0
    for left, right in zip(sheets[:half], sheets[half:], strict=True):
        held = [replace(line, runs=[*line.runs]) for line in left.lines]
        for line in right.lines:
            lines += 1
            near = min(held, key=lambda other: abs(other.y - line.y), default=None)
            if near is None or abs(near.y - line.y) > line.size * 0.4:
                alone += 1
                continue
            near.runs += [
                replace(
                    run, words=tuple((x0 + _BESIDE, x1 + _BESIDE, w) for x0, x1, w in run.words)
                )
                for run in line.runs
            ]
        moved = [(y, x0 + _BESIDE, x1 + _BESIDE) for y, x0, x1 in right.rules]
        across = [(x + _BESIDE, low, high) for x, low, high in right.uprights]
        joined.append(
            replace(left, lines=held, rules=left.rules + moved, uprights=left.uprights + across)
        )
    # A phone at the wrong firm is worse than no list.
    if alone > 2 + lines * 0.02:
        raise _changed_pdf(entry, f"{alone} lines of the right-hand pages have no line on the left")
    return joined


def _pdf_rows(content: bytes, plan: PdfTable, entry: Directory) -> list[list[list[str]]]:
    """The rows of a table that is published as a PDF. Each cell is a list of its lines."""
    sheets = _pdf_sheets(content, entry)
    skip = [re.compile(text) for text in plan.skip]
    names = [_bare(re.sub(r"#\d+$", "", name)) for name in plan.columns]
    given = [edge for edge in plan.columns.values() if edge is not None]
    if plan.titled:
        for sheet in sheets:
            _find_headers(sheet, names)
        if not any(sheet.headers for sheet in sheets):
            raise _changed_pdf(entry, "no page has the names of the columns above the rows")
        while not sheets[0].headers:
            # A cover page has no table.
            sheets.pop(0)
        titles = {line.text for s in sheets if s.headers for line in s.lines[: s.headers[0][0]]}
        for sheet in sheets:
            # Later pages often repeat the title of the first one, without the names.
            while not sheet.headers and sheet.lines and sheet.lines[0].text in titles:
                sheet.lines.pop(0)
    if given:
        for sheet in sheets:
            sheet.edges = given
            for n, (left, right) in enumerate(sheet.names):
                if _column_at((left + right) / 2, given) != n:
                    raise _changed_pdf(entry, "a column stands at another place")
    else:
        _find_edges(sheets, skip, entry)
    return _pdf_records(sheets, skip, plan, entry)


def _pdf_cards(sheets: Sequence[_Sheet], plan: PdfCards, entry: Directory) -> list[list[str]]:
    """The parts of each card. A card ends at a blank line, at the next card or with the page."""
    starts = re.compile(plan.starts_with)
    cards: list[list[str]] = []
    above: list[dict[str, str]] = []
    now = dict.fromkeys(plan.headings, "")
    for sheet in sheets:
        for n, left in enumerate(plan.cards):
            right = plan.cards[n + 1] if n + 1 < len(plan.cards) else math.inf
            card: list[str] | None = None
            before = math.inf
            for line in sheet.lines:
                titles = _titles(line, plan)
                if here := {name: text for name, column, text in titles if column == n}:
                    now |= here
                    card, before = None, math.inf
                    continue
                runs = [
                    run
                    for run in line.runs
                    if left - 2 <= run.x0 < right - 2 and not _is_title(run, titles, plan)
                ]
                if not runs:
                    continue
                text = _Line(line.y, line.size, runs).text
                apart = before - line.y > line.size * plan.gap
                if (apart or not plan.after_gap) and starts.search(text):
                    card = [text]
                    cards.append(card)
                    above.append(dict(now))
                elif card is not None and not apart:
                    card.append(text)
                else:
                    card = None
                before = line.y
    if not cards:
        raise _changed_pdf(entry, "no card was found")
    wanted = [re.compile(text) for text in plan.fields.values()]
    rows = []
    for card, held in zip(cards, above, strict=True):
        parts = [part.search(" | ".join(card)) for part in wanted]
        # A name or a street over two lines is one text again.
        cells = [(found[1] or "").replace(" | ", " ") if found else "" for found in parts]
        rows.append([*cells, *held.values()])
    for n, name in enumerate((*plan.fields, *plan.headings)):
        if not any(row[n] for row in rows):
            raise _changed_pdf(entry, f"no card has {name}")
    return [[*plan.fields, *plan.headings], *rows]


def _titles(line: _Line, plan: PdfCards) -> list[tuple[str, int, str]]:
    """The headings on this line, with the column of cards that each one stands over."""
    found: list[tuple[str, int, str]] = []
    ends = [*plan.cards[1:], math.inf]
    for name, heading in plan.headings.items():
        for n, left in enumerate(heading.lefts):
            if not any(abs(run.x0 - left) <= 2 for run in line.runs):
                continue
            # It goes up to the heading of the next column.
            right = min([ends[n], *(other for other in heading.lefts if other > left)])
            runs = [run for run in line.runs if left - 2 <= run.x0 < right - 2]
            text = _Line(line.y, line.size, runs).text
            if re.fullmatch(heading.fits, text):
                found.append((name, n, text))
    return found


def _is_title(run: _Run, titles: Sequence[tuple[str, int, str]], plan: PdfCards) -> bool:
    """This text belongs to a heading of the next column, not to a card of this one."""
    return any(abs(run.x0 - plan.headings[name].lefts[n]) <= 2 for name, n, _ in titles)


def _pdf_as_csv(content: bytes, entry: Directory) -> bytes:
    """A PDF table as the CSV file that the rest of this reader takes."""
    plan = entry.pdf
    if isinstance(plan, PdfCards):
        return _as_csv(_pdf_cards(_pdf_sheets(content, entry), plan, entry))
    assert plan is not None
    apart = [name for name in plan.columns if f"{name}@lines" in entry.sources]
    places = [[*plan.columns].index(name) for name in apart]
    rows = [[*plan.columns, *(f"{name}@lines" for name in apart)]]
    for record in _pdf_rows(content, plan, entry):
        rows.append([" ".join(cell) for cell in record] + [" | ".join(record[n]) for n in places])
    return _as_csv(rows)


def _pdf_records(
    sheets: Sequence[_Sheet], skip: Sequence[re.Pattern[str]], plan: PdfTable, entry: Directory
) -> list[list[list[str]]]:
    order = [*plan.columns]
    first = order.index(plan.starts) if plan.starts else 0
    starts = re.compile(plan.starts_with) if plan.starts_with else None
    pages = []
    for sheet in sheets:
        pages.append(_body(sheet, skip))
        for line in pages[-1]:
            _fill_cells(line, sheet.edges)
    if plan.titled:
        _check_places(sheets, entry)
    records: list[list[_Line]] = []
    loose: list[int] = []
    for number, (sheet, lines) in enumerate(zip(sheets, pages, strict=True), 1):
        begins = [
            bool(line.cells.get(first))
            and (starts is None or bool(starts.search(line.cells[first])))
            for line in lines
        ]
        found, left = _grouped(lines, begins, sheet, plan, entry, records)
        records += found
        loose += [number] * left
    if not records:
        raise _changed_pdf(entry, "no row was found under the names of the columns")
    alone = sum(len({n for line in record for n in line.cells}) == 1 for record in records)
    if len(order) > 2 and alone > 2 + len(records) * 0.03:
        raise _changed_pdf(
            entry,
            f"{alone} rows have one cell only. Name a column with one line in each row in starts",
        )
    if len(loose) > 3 + len(records) * 0.02:
        raise _changed_pdf(
            entry, f"{len(loose)} lines belong to no row, the first one on page {loose[0]}"
        )
    return [
        [[line.cells[n] for line in record if n in line.cells] for n in range(len(order))]
        for record in records
    ]


def _grouped(
    lines: Sequence[_Line],
    begins: Sequence[bool],
    sheet: _Sheet,
    plan: PdfTable,
    entry: Directory,
    before: list[list[_Line]],
) -> tuple[list[list[_Line]], int]:
    """The lines of each row on one page, and how many lines belong to none."""
    rows = [n for n, begin in enumerate(begins) if begin]
    if not rows:
        return [], len(lines)
    if len(rows) == len(lines):
        return [[line] for line in lines], 0
    if plan.wrap is None:
        return _by_rules(lines, begins, sheet, entry)
    found: list[list[_Line]] = []
    if plan.wrap == "below":
        loose = 0
        for n, line in enumerate(lines):
            held = found[-1] if found else before[-1] if before else None
            if begins[n]:
                found.append([line])
            elif held is None or (n and _far(lines[n - 1], line)):
                loose += 1
            else:
                held.append(line)
        return found, loose
    if plan.wrap == "above":
        waiting: list[_Line] = []
        for n, line in enumerate(lines):
            waiting.append(line)
            if begins[n]:
                found.append(waiting)
                waiting = []
        return found, len(waiting)
    # around: the name of a row stands in the middle of its cells, so they reach as far up as down.
    at = loose = 0
    for n in rows:
        top = lines[at].y - lines[n].y
        tight = [lines[at].y - lines[at + 1].y] if at < n else []
        room = (tight[0] if tight else lines[n].size) * 0.4
        end = n
        while end + 1 < len(lines) and lines[n].y - lines[end + 1].y <= top + room:
            end += 1
            if begins[end]:
                return _by_nearness(lines, rows, entry)
        # A cell of one line can stand a little higher than the others.
        if abs((lines[n].y - lines[end].y) - top) > max(room, lines[n].size * 0.75):
            loose += 1
        found.append(list(lines[at : end + 1]))
        at = end + 1
        if at >= len(lines):
            break
    return found, loose + len(lines) - at


def _by_nearness(
    lines: Sequence[_Line], rows: Sequence[int], entry: Directory
) -> tuple[list[list[_Line]], int]:
    """Each line goes to the row it stands closest to. For cells that are a little out of line."""
    held: dict[int, list[int]] = {n: [n] for n in rows}
    ends = [-1, *rows, len(lines)]
    loose = 0
    for above, below in pairwise(ends):
        for n in range(above + 1, below):
            up = lines[above].y - lines[n].y if above >= 0 else math.inf
            down = lines[n].y - lines[below].y if below < len(lines) else math.inf
            if abs(up - down) < lines[n].size * 0.1:
                raise _changed_pdf(
                    entry,
                    "a line stands right between two rows. Does starts_with fit every row, "
                    "and is wrap right?",
                )
            held[above if up < down else below].append(n)
    for row, numbers in held.items():
        numbers.sort()
        top, bottom = lines[numbers[0]], lines[numbers[-1]]
        reach = (top.y - lines[row].y) - (lines[row].y - bottom.y)
        gaps = any(_far(lines[a], lines[b]) for a, b in pairwise(numbers))
        loose += gaps or abs(reach) > lines[row].size * 1.5
    return [[lines[n] for n in numbers] for numbers in held.values()], loose


def _far(one: _Line, other: _Line) -> bool:
    return one.y - other.y > max(one.size, other.size) * 2.2


def _by_rules(
    lines: Sequence[_Line], begins: Sequence[bool], sheet: _Sheet, entry: Directory
) -> tuple[list[list[_Line]], int]:
    """Rows that stand between drawn lines or in boxes."""
    left = min(run.x0 for line in lines for run in line.runs)
    right = max(run.x1 for line in lines for run in line.runs)
    heights: list[tuple[float, float]] = []
    for y, x0, x1 in sorted(sheet.rules, reverse=True):
        width = max(0.0, min(x1, right) - max(x0, left))
        if heights and heights[-1][0] - y < 1.5:
            heights[-1] = (heights[-1][0], heights[-1][1] + width)
        else:
            heights.append((y, width))
    drawn = [y for y, width in heights if width > (right - left) * 0.6]
    bands: dict[int, list[int]] = {}
    for n, line in enumerate(lines):
        middle = line.y + line.size * 0.3
        bands.setdefault(sum(y > middle for y in drawn), []).append(n)
    if any(sum(begins[n] for n in held) > 1 for held in bands.values()):
        raise _changed_pdf(
            entry,
            "cells go over several lines and no drawn line parts the rows. Say where the other "
            "lines stand with wrap",
        )
    rows = [[lines[n] for n in held] for held in bands.values() if any(begins[n] for n in held)]
    return rows, len(lines) - sum(map(len, rows))


# ------------------------------------------------------------------------ ordinary web pages


def dig(value: JsonValue | None, path: str) -> JsonValue | None:
    """Follow ``title.raw`` or ``tags.*.name``. A name that holds a dot wins over a path."""
    if not path:
        return value
    if isinstance(value, str) and value[:1] in ("{", "["):
        # Some pages keep JSON as text inside JSON.
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if isinstance(value, dict) and path in value:
        return value[path]
    first, _, rest = path.partition(".")
    if first == "*":
        if not isinstance(value, list):
            return None
        return [found for item in value if (found := dig(item, rest)) not in (None, "")]
    if isinstance(value, dict):
        return dig(value.get(first), rest)
    if isinstance(value, list) and first.isdigit() and int(first) < len(value):
        return dig(value[int(first)], rest)
    return None


def plain_text(value: JsonValue | None) -> str | None:
    if value is None or isinstance(value, (dict, list, bool)):
        return None
    return " ".join(str(value).split()) or None


def _picked(node: Tag, source: str, page: str) -> JsonValue | None:
    """The text or attribute of every element that a selector finds. One alone is plain text.

    ``@lines`` puts a bar between the lines of an address, so a pattern can tell them apart.
    """
    selector, _, attribute = source.partition("@")
    found = node.select(selector) if selector.strip() else [node]
    texts: list[JsonValue] = []
    for item in found:
        if attribute in ("", "lines"):
            given: Any = item.get_text(" | " if attribute else " ", strip=True)
        else:
            given = item.get(attribute)
        text = " ".join(given) if isinstance(given, list) else given
        if text and attribute in ("href", "src") and not re.match(r"(?i)(tel|mailto):", text):
            text = urljoin(page, text)
        if text and text.strip():
            texts.append(" ".join(text.split()))
    return None if not texts else texts[0] if len(texts) == 1 else texts


@dataclass
class _Asked:
    """A page on its way, and how many questions wait for it."""

    task: asyncio.Task[HttpResult] | None = None
    waiting: int = 0
    sent: bool = False


class WebReader(Reader):
    """Pages of a site, one at a time, with a pause between them."""

    pause = 1.0

    # Which list, the page or the site's own link to it, and rows of it that were used already.
    shape = ((int,), (int, str), (int,))

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__(settings, http)
        self._locks: dict[str, asyncio.Lock] = {}
        self._next_at: dict[str, float] = {}
        self._pages: dict[str, tuple[float, HttpResult]] = {}
        self._asked: dict[str, _Asked] = {}

    async def _page(
        self,
        entry: Directory,
        url: str,
        params: Mapping[str, str | int] | None = None,
        *,
        form: bool = False,
        item: bool = False,
    ) -> HttpResult:
        """A page that was asked for goes on loading when the question stops waiting, so the next
        question finds it. A page that is still in the queue is not asked for then."""
        # Lists can send different things to one address, and then they get different pages.
        # The page of one company is a plain page, however the list is asked for.
        send = "form" if form else "query" if item else entry.pages.send
        how = (send, entry.pages.body, entry.pages.page_form)
        key = f"{url} {sorted((params or {}).items())} {how}"
        asked = self._asked.get(key)
        if asked is None:
            asked = self._asked[key] = _Asked()
            asked.task = asyncio.create_task(self._fetched(entry, url, params, send, key, asked))

            def ended(done: asyncio.Task[HttpResult]) -> None:
                if self._asked.get(key) is asked:
                    self._asked.pop(key)
                if not done.cancelled():
                    done.exception()  # nobody may be there to hear it

            asked.task.add_done_callback(ended)
        assert asked.task is not None
        asked.waiting += 1
        try:
            return await asyncio.shield(asked.task)
        finally:
            asked.waiting -= 1
            if not asked.waiting and not asked.sent:
                asked.task.cancel()
                if self._asked.get(key) is asked:
                    self._asked.pop(key)

    async def _fetched(
        self,
        entry: Directory,
        url: str,
        params: Mapping[str, str | int] | None,
        send: str,
        key: str,
        asked: _Asked,
    ) -> HttpResult:
        async with self._locks.setdefault(entry.host, asyncio.Lock()):
            now = time.monotonic()
            self._pages = {k: held for k, held in self._pages.items() if held[0] > now}
            if key in self._pages:
                asked.sent = True
                until, page = self._pages[key]
                age = timedelta(seconds=_PAGE_MEMORY_SECONDS - (until - now))
                note_held(datetime.now(UTC) - age)
                return page
            if (wait := self._next_at.get(entry.host, now) - now) > 0:
                await asyncio.sleep(wait)
            asked.sent = True
            try:
                if send == "json":
                    result = await self._send_json(entry, url, params or {})
                elif send == "form" and params:
                    hidden = await self._hidden(entry) if entry.pages.page_form else {}
                    result = await self._send(entry, url, hidden | {**params})
                else:
                    result = await self._get(entry, url, params)
            finally:
                self._next_at[entry.host] = time.monotonic() + PAGE_SECONDS * self.pause
            self._pages[key] = (time.monotonic() + _PAGE_MEMORY_SECONDS, result)
            while sum(len(held.content) for _, held in self._pages.values()) > _MOST_PAGE_BYTES:
                self._pages.pop(next(iter(self._pages)))
            return result

    async def _hidden(self, entry: Directory) -> dict[str, Any]:
        """The fields that a form on the page holds already. The page is kept for a while."""
        key = f"form on {entry.base}"
        if key not in self._pages:
            page = await self._get(entry, entry.base)
            self._pages[key] = (time.monotonic() + _PAGE_MEMORY_SECONDS, page)
            await asyncio.sleep(PAGE_SECONDS * self.pause)
        return _form_values(self._pages[key][1], str(entry.pages.page_form), entry)

    async def _send(
        self, entry: Directory, url: str, params: Mapping[str, str | int]
    ) -> HttpResult:
        form = {name: str(value) for name, value in params.items()}
        with _same_site(entry):
            result = await self._http.post_form(url, form=form, allowed_hosts=(entry.host,))
        succeed(result, entry)
        return result

    async def _send_json(
        self, entry: Directory, url: str, params: Mapping[str, str | int]
    ) -> HttpResult:
        body = cast(JsonValue, {**entry.pages.body, **params})
        with _same_site(entry):
            result = await self._http.post_json(url, json_body=body, allowed_hosts=(entry.host,))
        succeed(result, entry)
        return result

    # Which pages a question needs

    def _walks(self, entry: Directory, asked: Question) -> tuple[list[dict[str, str]], set[str]]:
        """The parameter sets to walk one after another, and the parts of the question they send."""
        pages, place = entry.pages, asked.place
        sent = {"industry"}
        fixed: dict[str, str] = {}
        towns: list[dict[str, str]] = [{}]
        each = dict(pages.each)
        for part, rule in pages.filters.items():
            value = getattr(place, part, None)
            if part == "query" and asked.words:
                # A site may look for the words side by side, so send one and check the rest here.
                value = max(asked.words, key=len) if rule.loose else " ".join(asked.words)
                value = None if rule.loose and len(value) < 3 else value
            if value:
                fixed[rule.param] = _styled(value, part, rule)
                if part == "city":
                    # A site compares letters, and one page prints St. Marys, the next Saint Marys.
                    ways = [_styled(text, part, rule) for text in town_spellings(value)]
                    towns = [{rule.param: text} for text in dict.fromkeys(ways)]
                if not rule.loose:
                    sent.add(part)
        if place and place.region and "region" in each:
            one = each["region"].get(place.region)
            each["region"] = {place.region: one} if one is not None else {}
            sent.add("region")
        if asked.words and "letter" in each:
            # The first word is the best guess. Names with another first word come later.
            first = asked.words[0][0].upper()
            letters = each["letter"]
            each["letter"] = dict(sorted(letters.items(), key=lambda item: item[0] != first))
        walks: list[dict[str, str]] = []
        trades = asked.industries or (entry.industries.values() if entry.only_trades else ())
        wheres = [industry.where for industry in trades] or [{}]
        if pages.trades_on_row:
            wheres = [{}]
        for where in [{}] if {} in wheres else wheres:
            choices = {name: list(values.values()) for name, values in each.items()}
            for name, value in where.items():
                choices[name] = [value] if isinstance(value, str) else list(value)
            for town, combination in product(towns, [*product(*choices.values())]):
                walk = fixed | town | dict(zip(choices, combination, strict=True))
                if walk not in walks:
                    walks.append(walk)
        return walks, sent

    def _address(
        self, entry: Directory, walk: Mapping[str, str], at: JsonValue
    ) -> tuple[str, dict[str, str | int]]:
        pages = entry.pages
        params: dict[str, str | int] = dict(pages.params)
        if pages.size_param and pages.size:
            params[pages.size_param] = pages.size
        url = entry.base
        for name, value in walk.items():
            slot = f"{{{name}}}"
            # Only the entry has places to fill. The words of a question are sent as they are.
            slots = [key for key, held in pages.params.items() if slot in str(held)]
            for key in slots:
                params[key] = str(params[key]).replace(slot, value)
            if slot in url:
                url = url.replace(slot, quote(value, safe=""))
            elif not slots:
                params[name] = value
        if isinstance(at, str):
            # The site's own link to its next page. Only the path is kept, so the host is fixed.
            return urljoin(f"https://{entry.host}/", at), {}
        if pages.next in ("page", "offset"):
            if f"{{{pages.next}}}" in url:
                url = url.replace(f"{{{pages.next}}}", str(at))
            elif at != (pages.first if pages.next == "page" else 0):
                params[pages.param] = cast(int, at)
        return url, params

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        walks, sent = self._walks(entry, asked)
        parts = asked_parts(entry, asked)
        if not walks:
            return Batch(rows=[], next=None, url=entry.homepage, total=0)
        first: JsonValue = entry.pages.first if entry.pages.next == "page" else 0
        given = token or [0, first, 0]
        part, at, skip = int(cast(int, given[0])), given[1], int(cast(int, given[2]))
        if part >= len(walks):
            raise InvalidOptions("This cursor does not fit the directory. Start again without it.")
        url, params = self._address(entry, walks[part], at)
        result = await self._list_page(entry, url, params)
        rows, following, total = self._parse(entry, result, at)
        if entry.repeats:
            rows = _one_row_each(rows, entry)
            total = len(rows)
        if not rows and at == first and walks == [{}]:
            # Nothing was filtered, so a list without companies is not the list.
            raise _not_the_list(entry)
        rows = [row | _walked(entry, walks[part]) for row in rows]
        people = None
        if entry.pages.trades_on_row:
            rows = [_readable(row, entry) for row in rows]
            if entry.pages.next == "none" and len(walks) == 1:
                # The whole list is here, so it can be sorted out and counted.
                rows, people = _sorted_out(rows, entry, asked)
                total = len(rows)
            else:
                sent.discard("industry")
        after: Token | None = None
        if following is not None:
            after = [part, following, 0]
        elif part + 1 < len(walks):
            after = [part + 1, first, 0]
        step = f"page {at}" if entry.pages.next == "page" else "one page"
        return Batch(
            rows=[([part, at, n], row) for n, row in enumerate(rows)][skip:],
            next=after,
            total=total if len(walks) == 1 else None,
            people=people,
            url=result.url,
            unsent=frozenset(parts - sent)
            | ({"active", "industry"} - sent & table_parts(entry, asked).keys()),
            where=f"{step} of list {part + 1} of {len(walks)}" if len(walks) > 1 else step,
        )

    async def _list_page(
        self, entry: Directory, url: str, params: Mapping[str, str | int]
    ) -> HttpResult:
        return await self._page(entry, url, params)

    @abstractmethod
    def _parse(
        self, entry: Directory, result: HttpResult, at: JsonValue
    ) -> tuple[list[Row], JsonValue, int | None]:
        """The rows of one page, the next page or nothing, and the site's count."""

    def _following(
        self, entry: Directory, at: JsonValue, found: int, total: int | None, more: str | None
    ) -> JsonValue:
        pages = entry.pages
        if pages.next == "none" or not found:
            return None
        if pages.next == "link":
            parsed = urlsplit(more or "")
            if not more or parsed.hostname != entry.host:
                return None
            return parsed.path + (f"?{parsed.query}" if parsed.query else "")
        number = int(cast(int, at))
        if pages.more is not None and more is None:
            return None
        if pages.next == "offset":
            end = number + found
            if (total is not None and end >= total) or (pages.size and found < pages.size):
                return None
            return end
        if pages.size:
            done = (number - pages.first) * pages.size + found
            if found < pages.size or (total is not None and done >= total):
                return None
        return number + 1

    async def one(self, entry: Directory, asked: Question) -> Batch:
        if entry.item is None:
            raise InvalidOptions(
                f"{entry.name} has no page for one company. Use listings.search with query."
            )
        url = self.row_url(entry, asked.key)
        if not _is_own_key(entry, asked.key, url):
            raise InvalidOptions(f"{entry.name} has no ID like {'|'.join(asked.key)!r}")
        result = await self._page(entry, url, self._item_params(entry), item=True)
        return Batch(rows=[([0], self._company(entry, result))], next=None, url=result.url)

    def _item_params(self, entry: Directory) -> dict[str, str | int]:
        return {}

    def _company(self, entry: Directory, result: HttpResult) -> Row:
        page = _soup(result)
        columns = entry.item.columns.values() if entry.item else ()
        return {name: _picked(page, name, result.url) for c in columns for name in c.source}

    def row_url(self, entry: Directory, key: Sequence[str]) -> str:
        if entry.item is None:
            return entry.homepage
        return entry.item.url.replace("{key}", quote("/".join(key), safe="/%"))


def _walked(entry: Directory, walk: Mapping[str, str]) -> Row:
    """Our own code for the part of the list that a row was found in, such as CO."""
    found: Row = {}
    for name, values in entry.pages.each.items():
        if f"each.{name}" in entry.sources and name in walk:
            found[f"each.{name}"] = next(
                (code for code, value in values.items() if value == walk[name]), walk[name]
            )
    return found


def _readable(row: Row, entry: Directory) -> Row:
    """The trades of a row as a person reads them. JSON of a site often holds &amp; for &."""

    def read(cell: JsonValue) -> JsonValue:
        if isinstance(cell, list):
            return [read(item) for item in cell]
        return html.unescape(cell) if isinstance(cell, str) else cell

    names = {name for industry in entry.industries.values() for name in industry.where}
    return row | {name: read(row.get(name)) for name in names}


def _sorted_out(rows: list[Row], entry: Directory, asked: Question) -> tuple[list[Row], int | None]:
    """The companies in the trades that were asked for, and how many people fit too."""
    trade = table_parts(entry, asked).get("industry")
    rule = company_condition(entry)
    held = [row for row in rows if trade is None or holds(trade, row)]
    firms = [row for row in held if rule is None or holds(rule, row)]
    return firms, len(held) - len(firms) if rule else None


def _is_own_key(entry: Directory, key: Sequence[str], url: str) -> bool:
    """A key opens the page of a company and no other page of the site."""
    pieces = [piece for part in key for piece in re.split(r"[/\\]", unquote(part))]
    if any(piece.strip() in ("", ".", "..") for piece in pieces):
        return False
    column = entry.key_column[0]
    if len(key) > 1 or not column.pattern or not column.source[0].endswith("@href"):
        return True
    found = re.search(column.pattern, url)
    return found is not None and found[1] in (key[0], quote(key[0], safe="/%"))


def _styled(value: str, part: str, rule: SiteFilter) -> str:
    if rule.style == "as_typed" or rule.style == "code":
        return value
    name = region_name(value) if part == "region" else value
    name = country_name(value) if part == "country" else name
    if rule.style == "slug":
        return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    return name.lower() if rule.style == "lower" else name


def _soup(result: HttpResult) -> BeautifulSoup:
    wide = result.content[:2] in (b"\xff\xfe", b"\xfe\xff")
    return _markup(result.content.decode("utf-16", "replace") if wide else result.text)


def _markup(text: str) -> BeautifulSoup:
    # A cut off sign such as "It&#<a" makes the parser drop everything after it.
    text = re.sub(r"&#(?!\d|[xX][0-9a-fA-F])", "&amp;#", text)
    return BeautifulSoup(text, "html.parser")


def _not_the_list(entry: Directory) -> UpstreamError:
    return UpstreamError(
        f"{entry.name} sent a page without its company list. The layout changed, or the site sent "
        "a block or login page. This is not evidence that no company fits."
    )


def _number_in(text: str | None) -> int | None:
    found = re.search(r"\d[\d,.\s]*", text or "")
    digits = re.sub(r"\D", "", found[0]) if found else ""
    return int(digits) if digits else None


class HtmlCards(WebReader):
    def _parse(
        self, entry: Directory, result: HttpResult, at: JsonValue
    ) -> tuple[list[Row], JsonValue, int | None]:
        pages, reply = entry.pages, None
        if pages.html_in:
            reply = result.json()
            text = dig(reply, pages.html_in)
            if not isinstance(text, str):
                raise _not_the_list(entry)
            page = _markup(text)
        else:
            page = _soup(result)
        if pages.frame and page.select_one(pages.frame) is None:
            raise _not_the_list(entry)
        cards = list(page.select(pages.rows))
        anywhere = any(one.strip() in _ON_ANY_PAGE for one in (pages.frame or "").split(","))
        if not cards and anywhere and not _is_whole_page(page):
            raise _not_the_list(entry)
        above = _headings_above(page, cards, entry.headings)
        if pages.flat:
            cards = _flat_cards(cards, [n for s in entry.headings.values() for n in page.select(s)])
        inside = [name for name in entry.sources if name not in entry.headings]
        rows = [
            {name: _picked(card, name, result.url) for name in inside} | held
            for card, held in zip(cards, above, strict=True)
        ]
        total = _site_total(entry, result, page if reply is None else reply)
        if pages.html_in and pages.frame is None and not rows and total is None:
            # Nothing says that this text is the list and that nobody is on it.
            raise _not_the_list(entry)
        _agree(entry, total if at == pages.first else 0, 0, rows)
        link = _first_link(page, pages.more, result.url)
        return rows, self._following(entry, at, len(rows), total, link), total


# A block page has these too, so as a frame they say nothing about an empty list.
_ON_ANY_PAGE = frozenset(("html", "head", "title", "body", "main", "h1", "h2", "div", "p"))
_MENU_LINKS = 10


def _is_whole_page(page: Tag) -> bool:
    """A page of the site has its menu. Block, waiting and login pages have few links or ask for a
    password."""
    asks = page.select_one("input[type=password]") is not None
    return not asks and len(page.select("a[href]")) >= _MENU_LINKS


def _headings_above(page: Tag, cards: Sequence[Tag], wanted: Mapping[str, str]) -> list[Row]:
    """For each card the text of the last heading before it, such as the state of a group."""
    if not wanted:
        return [{} for _ in cards]
    at = {id(tag): n for n, tag in enumerate(page.find_all(True))}
    found = {name: page.select(selector) for name, selector in wanted.items()}
    places = {name: [at[id(tag)] for tag in tags] for name, tags in found.items()}
    rows: list[Row] = []
    for card in cards:
        row: Row = {}
        for name, tags in found.items():
            before = bisect_right(places[name], at[id(card)] - 1)
            text = tags[before - 1].get_text(" ", strip=True) if before else ""
            row[name] = " ".join(text.split()) or None
        rows.append(row)
    return rows


def _flat_cards(starts: Sequence[Tag], headings: Sequence[Tag]) -> list[Tag]:
    """Companies without a box of their own: each start with all that follows up to the next one."""
    ends = {id(tag) for tag in (*starts, *headings)}
    ends |= {id(outer) for tag in (*starts, *headings) for outer in tag.parents}
    cards = []
    for start in starts:
        after = takewhile(lambda item: id(item) not in ends, start.next_siblings)
        card = Tag(name="div")
        for item in [start, *after]:
            card.append(copy(item))
        cards.append(card)
    return cards


def _first_link(page: Tag, selector: str | None, url: str) -> str | None:
    found = page.select_one(selector) if selector else None
    link = found.get("href") if found else None
    return urljoin(url, link) if isinstance(link, str) else ("" if found else None)


def _site_total(entry: Directory, result: HttpResult, held: Tag | JsonValue) -> int | None:
    source = entry.pages.total
    if not source:
        return None
    if source.startswith("text:"):
        said = re.search(source.removeprefix("text:"), result.text)
        total = _number_in(said[1]) if said else None
    elif source.startswith("header:"):
        total = _number_in(result.header(source.removeprefix("header:")))
    elif isinstance(held, Tag):
        found = held.select_one(source)
        total = _number_in(found.get_text(" ", strip=True)) if found else None
    else:
        total = _number_in(plain_text(dig(held, source)))
    if total is None and not isinstance(held, Tag):
        raise _not_the_list(entry)
    return total


class JsonList(WebReader):
    # Plain data is less work for a site than a page that it draws, so one second is enough.
    pause = 0.5

    def _parse(
        self, entry: Directory, result: HttpResult, at: JsonValue
    ) -> tuple[list[Row], JsonValue, int | None]:
        reply = self._json(entry, result)
        listed = dig(reply, entry.pages.rows)
        if isinstance(listed, str) and listed.startswith("["):
            with suppress(ValueError):
                listed = json.loads(listed)
        if (mark := entry.pages.row_divider) and isinstance(listed, list):
            listed = [
                [cell.strip() for cell in row.split(mark)] if isinstance(row, str) else None
                for row in listed
            ]
        if isinstance(listed, list) and listed and all(isinstance(row, list) for row in listed):
            # A table script sends cells without names. Their position is the name then.
            cells = cast(list[list[JsonValue]], listed)
            listed = [{str(n): cell for n, cell in enumerate(row)} for row in cells]
        found = _objects(listed, entry)
        total = _site_total(entry, result, reply)
        _agree(entry, total if at == entry.pages.first else 0, 0, found)
        rows = [{name: _from_json(item, name) for name in entry.sources} for item in found]
        link = plain_text(dig(reply, entry.pages.more)) if entry.pages.more else None
        return rows, self._following(entry, at, len(rows), total, link), total

    @staticmethod
    def _json(entry: Directory, result: HttpResult) -> JsonValue:
        pages, text = entry.pages, result.text
        if pages.script is None and pages.script_after is None:
            return result.json()
        if pages.script:
            script = _soup(result).select_one(pages.script)
            text = script.string or "" if script else ""
        try:
            if pages.script_after:
                found = re.search(pages.script_after, text)
                if found is None:
                    text = _pushed_text(text)
                    found = re.search(pages.script_after, text)
                rest = text[found.end() :].lstrip() if found else ""
                held = json.JSONDecoder().raw_decode(rest)[0]
                return _unwrapped(held) if isinstance(held, str) else cast(JsonValue, held)
            return cast(JsonValue, json.loads(text))
        except ValueError as exc:
            raise _not_the_list(entry) from exc

    def _item_params(self, entry: Directory) -> dict[str, str | int]:
        return dict(entry.pages.params)

    def _company(self, entry: Directory, result: HttpResult) -> Row:
        if entry.item and entry.item.html:
            return super()._company(entry, result)
        reply = result.json()
        if not isinstance(reply, dict):
            raise _not_the_list(entry)
        return {name: _from_json(reply, name) for name in entry.sources}


_PUSHED = re.compile(r'self\.__next_f\.push\(\[\d+,("(?:[^"\\]|\\.)*")\]\)')


def _pushed_text(text: str) -> str:
    """The data of a page made with Next.js, which sends it as pieces of quoted text."""
    return "".join(json.loads(piece) for piece in _PUSHED.findall(text))


def _unwrapped(text: str) -> JsonValue:
    """JSON that stands in a script as text, plain or in base64."""
    if text.lstrip()[:1] not in ("{", "["):
        text = base64.b64decode(text, validate=True).decode()
    return cast(JsonValue, json.loads(text))


def _from_json(value: Row, name: str) -> JsonValue | None:
    """One source of a JSON row. ``@lines`` puts a bar between the lines of a text."""
    if not name.endswith("@lines"):
        return dig(value, name)
    text = dig(value, name.removesuffix("@lines"))
    if not isinstance(text, str):
        return None
    lines = (" ".join(line.split()) for line in re.split(r"(?i)<br\s*/?>|\r|\n", text))
    return " | ".join(line for line in lines if line) or None


class SchemaOrg(WebReader):
    """Company marks that sites put in their pages for search engines."""

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        if entry.pages.sitemap is None:
            return await super().read(entry, asked, token, want)
        links = await self._company_links(entry)
        # A company address holds its name, so only fitting pages are opened.
        slugs = [re.sub(r"[^a-z0-9]", "", urlsplit(link).path.casefold()) for link in links]
        words = [re.sub(r"[^a-z0-9]", "", word.casefold()) for word in asked.words]
        links = [
            link
            for link, slug in zip(links, slugs, strict=True)
            if all(word in slug for word in words)
        ]
        at = int(cast(int, token[1])) if token else 0
        if at >= len(links):
            return Batch(rows=[], next=None, total=len(links), url=entry.pages.sitemap)
        result = await self._page(entry, links[at])
        rows, _, _ = self._parse(entry, result, at)
        return Batch(
            rows=[([0, at, 0], row) for row in rows[:1]],
            next=[0, at + 1, 0] if at + 1 < len(links) else None,
            total=len(links),
            url=result.url,
            unsent=frozenset(asked_parts(entry, asked)),
            where=f"company page {at + 1} of {len(links)}",
        )

    async def _company_links(self, entry: Directory) -> list[str]:
        result = await self._page(entry, str(entry.pages.sitemap))
        try:
            root = SafeXml.fromstring(result.content)
        except (ParseError, DefusedXmlException, ValueError) as exc:
            raise UpstreamError(f"{entry.name} sent a site map that could not be read") from exc
        wanted = re.compile(entry.pages.company_page or "")
        links = [
            text
            for item in root.iter()
            if item.tag.endswith("}loc") or item.tag == "loc"
            if (text := (item.text or "").strip())
            and urlsplit(text).hostname == entry.host
            and wanted.search(text)
        ]
        if not links:
            raise UpstreamError(f"{entry.name} has no company pages in its site map")
        return list(dict.fromkeys(links))

    def _parse(
        self, entry: Directory, result: HttpResult, at: JsonValue
    ) -> tuple[list[Row], JsonValue, int | None]:
        page = _soup(result)
        found = [node for node in _marks(page) if _is_type(node, entry.pages.types)]
        framed = entry.pages.frame is not None and page.select_one(entry.pages.frame) is not None
        if not found and not framed:
            raise _not_the_list(entry)
        here = urlsplit(result.url).path
        rows: list[Row] = [
            {name: here if name == "@page" else dig(node, name) for name in entry.sources}
            for node in found
        ]
        total = _site_total(entry, result, page)
        link = _first_link(page, entry.pages.more, result.url)
        return rows, self._following(entry, at, len(rows), total, link), total

    def _company(self, entry: Directory, result: HttpResult) -> Row:
        rows = self._parse(entry, result, 0)[0]
        if not rows:
            raise _not_the_list(entry)
        return rows[0]


def _marks(page: Tag) -> Iterator[Row]:
    for script in page.select('script[type="application/ld+json"]'):
        try:
            held = json.loads(script.string or "", strict=False)
        except ValueError:
            continue
        waiting: list[Any] = [held]
        while waiting:
            node = waiting.pop(0)
            if isinstance(node, list):
                waiting = [*node, *waiting]
            elif isinstance(node, dict):
                yield node
                inner = [node.get(name) for name in ("@graph", "itemListElement", "item")]
                waiting = [*(item for item in inner if item), *waiting]


def _is_type(node: Row, wanted: Iterable[str]) -> bool:
    held = node.get("@type")
    names = held if isinstance(held, list) else [held]
    return any(str(name).rpartition("/")[2] in wanted for name in names)


class WildApricot(WebReader):
    """Member directories of Wild Apricot, which come as one script object.

    A row has its member number as ``id``, the fields as the site lays them out, such as ``c2.0.v``
    for the first field in the second column, and the first filled field of each type, such as
    ``type.2``. The site numbers its types: 2 is a website, 4 a choice from a list, 5 an email, 9
    a text and 23 a phone.
    """

    async def _list_page(
        self, entry: Directory, url: str, params: Mapping[str, str | int]
    ) -> HttpResult:
        page = await self._page(entry, url, params)
        form = re.search(r"MemberDirectoryListRenderer\.FormId = '(\d+)'", page.text)
        if form is None:
            raise _not_the_list(entry)
        address = f"https://{entry.host}/Sys/MemberDirectory/LoadMembers"
        return await self._page(entry, address, {"formId": form[1]}, form=True)

    def _parse(
        self, entry: Directory, result: HttpResult, at: JsonValue
    ) -> tuple[list[Row], JsonValue, int | None]:
        _, brace, body = result.text.partition("{")
        try:
            reply = json.loads(brace + body)
            listed = _script_object(reply["JsonStructure"])
            (members, numbers), total = listed["members"], reply["TotalCount"]
            rows = [
                {"id": str(number), "type": _by_type(member), **member}
                for member, number in zip(members, numbers, strict=True)
            ]
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise _not_the_list(entry) from exc
        if len(rows) != total:
            raise UpstreamError(
                f"{entry.name} counts {total} members and sent {len(rows)}, so its list has gaps"
            )
        return [{name: dig(row, name) for name in entry.sources} for row in rows], None, total


def _by_type(member: Row) -> Row:
    found: Row = {}
    for name, cells in member.items():
        for cell in cast(list[Row], cells) if re.fullmatch(r"c\d+", name) else []:
            if cell.get("v"):
                found.setdefault(str(cell.get("fft")), cell["v"])
    return found


_SCRIPT_PIECE = re.compile(r"'((?:[^'\\]|\\.)*)'|([A-Za-z_]\w*)(?=\s*:)", re.DOTALL)
_SCRIPT_SIGN = re.compile(r"\\(?:u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|(.))", re.DOTALL)


def _script_object(text: str) -> Any:
    """Read a JavaScript object with single quotes and bare names, which JSON does not allow."""

    def sign(found: re.Match[str]) -> str:
        code = found[1] or found[2]
        return (
            chr(int(code, 16))
            if code
            else {"n": "\n", "r": "\r", "t": "\t"}.get(found[3], found[3])
        )

    def piece(found: re.Match[str]) -> str:
        return json.dumps(found[2] if found[1] is None else _SCRIPT_SIGN.sub(sign, found[1]))

    return json.loads(_SCRIPT_PIECE.sub(piece, text))


READERS: dict[str, type[Reader]] = {
    "socrata": Socrata,
    "ckan": Ckan,
    "opendatasoft": Opendatasoft,
    "data_fair": DataFair,
    "dkan": Dkan,
    "arcgis": ArcGis,
    "table_file": TableFile,
    "html_cards": HtmlCards,
    "json_list": JsonList,
    "schema_org": SchemaOrg,
    "wild_apricot": WildApricot,
}
