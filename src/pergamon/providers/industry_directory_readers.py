"""Readers for industry directories: open tables, one CSV file and ordinary web pages.

Each reader has one job. It turns an entry, a question and a position into rows, the next position
and the publisher's own count. A question arrives as named parts, such as place and industry. A
reader sends the parts its publisher can filter by and names the rest, which the provider checks
row by row.
"""

from __future__ import annotations

import asyncio
import csv
import html
import io
import json
import re
import time
import zipfile
import zlib
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from functools import lru_cache
from itertools import islice, product
from typing import Any, Literal, cast
from urllib.parse import parse_qs, quote, unquote, urljoin, urlsplit
from xml.etree.ElementTree import ParseError

import httpx
from bs4 import BeautifulSoup, Tag
from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeXml
from openpyxl import load_workbook  # type: ignore[import-untyped]
from pydantic import JsonValue

from pergamon.config import Settings
from pergamon.errors import (
    InvalidOptions,
    UnsafeUpstreamURL,
    UpstreamError,
    UpstreamRateLimited,
)
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.providers.bulk_files import Memory, read_file
from pergamon.providers.industry_directory_entries import (
    LETTERS,
    ROWS_OF_COMPANY,
    TABLE_READERS,
    Column,
    Directory,
    Industry,
    Place,
    SiteFilter,
    country_name,
    fold,
    fold_county,
    plain_letters,
    region_name,
    spellings,
    without_accents,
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

Row = dict[str, JsonValue]
# Where to go on. Each reader has its own form, and only that reader reads it.
Token = list[JsonValue]

# Ordinary web pages are read one at a time on a host, with this pause between them.
PAGE_SECONDS = 2.0
_PAGE_MEMORY_SECONDS = 300.0
_MOST_ROWS_KEPT = 20_000
_MOST_QUESTIONS_KEPT = 20
_MOST_FILES_KEPT = 2
_MOST_UNPACKED_BYTES = 400_000_000
_MOST_VALUES = 100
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
    how: Literal["same", "starts", "holds"]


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


Leaf = Filter | NotEnded | Text | Differs
Node = Leaf | AllOf | AnyOf


def compiled(node: Node, leaf: Callable[[Leaf], str], words: tuple[str, str]) -> str:
    """One condition in the publisher's language. ``words`` are its AND and OR."""
    if isinstance(node, (AllOf, AnyOf)):
        joined = words[0] if isinstance(node, AllOf) else words[1]
        return "(" + joined.join(compiled(part, leaf, words) for part in node.parts) + ")"
    return leaf(node)


def holds(node: Node, row: Mapping[str, JsonValue]) -> bool:
    """The same condition for a row that is already here."""
    if isinstance(node, AllOf):
        return all(holds(part, row) for part in node.parts)
    if isinstance(node, AnyOf):
        return any(holds(part, row) for part in node.parts)
    cell = row.get(node.column)
    if isinstance(cell, list) and cell and not _is_about_blanks(node):
        # A company with several categories, or on several rows, fits when one of them does.
        fits = (holds(node, {**row, node.column: item}) for item in cell)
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
    return row_matches(row, [node])


def _is_about_blanks(node: Leaf) -> bool:
    return isinstance(node, Filter) and node.op in ("is_null", "not_null")


def _text_fits(node: Text, text: str) -> bool:
    if node.how == "same":
        return fold(text) in _folded(node.values)
    if node.how == "starts":
        return squeezed(text).startswith(tuple(map(squeezed, node.values)))
    return any(plain_letters(value) in plain_letters(text) for value in node.values)


@lru_cache(maxsize=1024)
def _folded(values: tuple[str, ...]) -> frozenset[str]:
    return frozenset(map(fold, values))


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
    """Exact values, or part of the text when a value starts or ends with ``*``."""
    values = [pattern] if isinstance(pattern, str) else list(pattern)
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


_COUNT_SECONDS = 25.0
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
    current: list[Node] = [*entry.active, *([newest] if newest else ())]
    current += [matching(name, words) for name, words in entry.active_words.items()]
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
        return Text(column, tuple(place_forms(place, part)), "same")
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

    def row_url(self, entry: Directory, key: Sequence[str]) -> str:
        """A public address of one row."""
        return entry.homepage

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
        try:
            result = await self._http.get(url, headers=headers, allowed_hosts=(entry.host,))
        except UnsafeUpstreamURL as exc:
            raise UpstreamError(f"{entry.name} sent us to another site, so it was not read") from (
                exc
            )
        succeed(result, entry)
        return result


def succeed(result: HttpResult, entry: Directory) -> None:
    """Raise with the publisher's own reason, such as the name of a column that is gone."""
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


def _objects(value: JsonValue | None, entry: Directory) -> list[Row]:
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise UpstreamError(f"{entry.name} sent an answer without rows, so it could not be read")
    return cast(list[Row], value)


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

    @abstractmethod
    async def _rows(self, entry: Directory, where: str, offset: int, want: int) -> HttpResult: ...

    @abstractmethod
    async def _line(self, entry: Directory, pick: str, where: str) -> Row: ...

    @abstractmethod
    def _held(self, result: HttpResult, entry: Directory) -> list[Row]: ...

    @abstractmethod
    def _sql(self, node: Node) -> str: ...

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
        base = " AND ".join(self._sql(node) for node in parts.values())
        people = self._sql(companies) if companies else None
        where = " AND ".join(text for text in (base, people) if text)
        result = await self._rows(entry, where, offset, want)
        rows = self._held(result, entry)
        total = left_out = None
        if token is None and not asked.key:
            line = await self._count(entry, self._counts(entry, people), base)
            if line is None and not rows:
                raise UpstreamError(
                    f"{entry.name} sent no rows and did not count in time, so this is not evidence "
                    "that no company fits"
                )
            if line is not None:
                total = _whole(line.get("total"), entry)
                if people:
                    found = _whole(line.get("companies"), entry) if total else 0
                    total, left_out = found, max(0, total - found)
            size = None if entry.repeats else total
        _agree(entry, size if token else total, offset, rows)
        end = offset + len(rows)
        left = end < size if size is not None else len(rows) >= want
        return Batch(
            rows=[([offset + n, size, newest], row) for n, row in enumerate(rows)],
            next=[end, size, newest] if rows and left else None,
            url=result.url,
            total=total,
            people=left_out,
            newest=newest,
        )

    async def _count(self, entry: Directory, pick: str, where: str) -> Row | None:
        """The count, or nothing when a large table needs too long. The rows are still good."""
        try:
            async with asyncio.timeout(_COUNT_SECONDS):
                return await self._line(entry, pick, where)
        except TimeoutError:
            return None

    async def _newest(self, entry: Directory, asked: Question) -> str | None:
        current = table_parts(entry, Question(today=asked.today)).get("active")
        where = self._sql(current) if current else ""
        pick = f"max({self._name(str(entry.newest))}) AS newest"
        return plain_text((await self._line(entry, pick, where)).get("newest"))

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
        result = await self._rows(entry, self._sql(node), 0, 50)
        rows = [(cast(Token, [0, None, None]), row) for row in self._held(result, entry)]
        return Batch(rows=rows, next=None, url=result.url)


class Socrata(SqlReader):
    async def _rows(self, entry: Directory, where: str, offset: int, want: int) -> HttpResult:
        columns = dict.fromkeys(source.split(".")[0] for source in entry.sources)
        params: dict[str, str | int] = {
            "$select": soql_select(columns),
            "$order": ",".join(
                [*(soql_order(c.source[0], False, False) for c in entry.key_column), ":id"]
            ),
            "$limit": want,
        }
        if offset:
            params["$offset"] = offset
        if where:
            params["$where"] = where
        return await self._query(entry, params)

    async def _line(self, entry: Directory, pick: str, where: str) -> Row:
        params: dict[str, str | int] = {"$select": pick}
        if where:
            params["$where"] = where
        rows = _objects((await self._query(entry, params)).json(), entry)
        return rows[0] if rows else {}

    def _held(self, result: HttpResult, entry: Directory) -> list[Row]:
        return _objects(result.json(), entry)

    def _name(self, column: str) -> str:
        return _soql_column(column)

    def _counts(self, entry: Directory, people: str | None) -> str:
        if not entry.repeats:
            held = f",sum(case({people},1,true,0)) as companies" if people else ""
            return f"count(*) as total{held}"
        key = " || '|' || ".join(f"{_soql_column(c.source[0])}::text" for c in entry.key_column)
        held = f",count(distinct case({people},{key})) as companies" if people else ""
        return f"count(distinct {key}) as total{held}"

    def _sql(self, node: Node) -> str:
        return compiled(node, _soql_leaf, (" AND ", " OR "))

    async def _query(self, entry: Directory, params: dict[str, str | int]) -> HttpResult:
        # The same setting that other Socrata sources use.
        token = self._settings.socrata_app_token
        headers = {"X-App-Token": token} if token else None
        result = await self._http.get(
            f"{entry.base}/resource/{entry.dataset}.json",
            params=params,
            headers=headers,
            allowed_hosts=(entry.host,),
        )
        if result.status_code == 429 and token:
            result = await self._http.post_json(
                f"{entry.base}/api/v3/views/{entry.dataset}/query.json",
                json_body=soda3_body(params),
                headers=headers,
                allowed_hosts=(entry.host,),
                timeout_seconds=SODA3_TIMEOUT_SECONDS,
            )
        if result.status_code == 429 and not token:
            raise UpstreamRateLimited(
                f"{entry.host} is limiting anonymous requests. Wait, or set a free Socrata app "
                "token in PERGAMON_SOCRATA_APP_TOKEN",
                upstream_status=429,
                details={"free_token_help": _TOKEN_HELP},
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

    async def _rows(self, entry: Directory, where: str, offset: int, want: int) -> HttpResult:
        fields = ",".join(_pg_identifier(name) for name in entry.sources)
        order = ",".join(_pg_identifier(column.source[0]) for column in entry.key_column)
        return await self._run(
            entry, f"SELECT {fields}", where, f" ORDER BY {order} LIMIT {want} OFFSET {offset}"
        )

    async def _line(self, entry: Directory, pick: str, where: str) -> Row:
        rows = self._held(await self._run(entry, f"SELECT {pick}", where, ""), entry)
        return rows[0] if rows else {}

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

    def _sql(self, node: Node) -> str:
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
        rows, total = _objects(held.get("records"), entry), _whole(held.get("total"), entry)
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
        found = _as_filters(node)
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
        rows, total = _objects(held.get("results"), entry), _whole(held.get("total_count"), entry)
        left_out = None
        if people and token is None:
            everyone = await self._get(entry, url, {"limit": 0} | ({"where": base} if base else {}))
            counted = everyone.json()
            line = counted.get("total_count") if isinstance(counted, dict) else None
            left_out = max(0, _whole(line, entry) - total)
        _agree(entry, total, offset, rows)
        return _offset_batch(rows, offset, want, total, url=result.url, people=left_out)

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


_LUCENE = re.compile(r'([+\-!(){}\[\]^"~*?:\\/&|<>=\s])')


class DataFair(Reader):
    """The table service of ADEME and other French publishers."""

    shape = ((str,), (int,))

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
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
        rows = _objects(held.get("results"), entry)
        # Only the first page has a count.
        total = _whole(held.get("total"), entry) if not after else None
        _agree(entry, total, 0, rows)
        left_out = None
        if people and token is None:
            everyone = (
                await self._get(entry, url, {"size": 0} | ({"qs": base} if base else {}))
            ).json()
            line = everyone.get("total") if isinstance(everyone, dict) else None
            left_out = max(0, _whole(line, entry) - (total or 0))
        link = held.get("next")
        found = parse_qs(urlsplit(link).query).get("after") if isinstance(link, str) else None
        return Batch(
            rows=[(cast(Token, [after, n]), row) for n, row in enumerate(rows)][skip:],
            next=[found[0], 0] if found and len(rows) == size else None,
            total=total,
            people=left_out,
            url=result.url,
        )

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
        rows, total = _objects(held.get("results"), entry), _whole(held.get("count"), entry)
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
    """One CSV or Excel file, also inside a ZIP. Only the rows that fit are kept."""

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__(settings, http)
        self._memory = Memory(900.0)
        self._files = Memory(900.0)

    async def read(
        self, entry: Directory, asked: Question, token: Token | None, want: int
    ) -> Batch:
        async def fetch() -> list[bytes]:
            held = []
            for n, url in enumerate((entry.base, *entry.more_files)):
                if n:
                    await asyncio.sleep(PAGE_SECONDS)
                file = await read_file(
                    self._http,
                    self._settings,
                    provider=entry.name,
                    url=url,
                    allowed_hosts=(entry.host, *([entry.file_host] if entry.file_host else ())),
                    max_bytes=entry.max_megabytes * 1_000_000,
                    whole=True,
                )
                held.append(file.content)
            return held

        async def load() -> tuple[list[Row], int, int | None, str]:
            # The next question about this file needs no second download.
            files = await self._files.remember(entry.id, fetch)
            _keep_newest(self._files, _MOST_FILES_KEPT)
            found = await asyncio.to_thread(_fitting_lines, files, entry, asked)
            return *found, entry.base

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


def _keep_newest(memory: Memory, most: int) -> None:
    while len(memory._kept) > most:
        memory._kept.pop(next(iter(memory._kept)))


def _lines(content: bytes, entry: Directory) -> Iterator[list[str]]:
    """The rows of a CSV or Excel file, header first."""
    if not content.startswith(b"PK"):
        text = io.TextIOWrapper(io.BytesIO(content), entry.encoding, errors="replace", newline="")
        yield from csv.reader(text, delimiter=entry.delimiter)
        return
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = [info for info in archive.infolist() if not info.is_dir()]
            if sum(info.file_size for info in names) > _MOST_UNPACKED_BYTES:
                raise UpstreamError(f"{entry.name} sent a file that is too large to unpack")
            if any(info.filename == "[Content_Types].xml" for info in names):
                book = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
                for cells in book.worksheets[0].iter_rows(values_only=True):
                    yield ["" if cell is None else str(cell) for cell in cells]
                return
            tables = [i for i in names if i.filename.lower().endswith((".csv", ".txt"))]
            if len(tables) != 1:
                raise UpstreamError(f"{entry.name} sent a ZIP file with {len(tables)} tables")
            with archive.open(tables[0]) as packed:
                unpacked = io.TextIOWrapper(packed, entry.encoding, errors="replace", newline="")
                yield from csv.reader(unpacked, delimiter=entry.delimiter)
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, KeyError, RuntimeError) as exc:
        raise UpstreamError(f"{entry.name} sent a file that could not be unpacked") from exc


def _table_rows(content: bytes, entry: Directory) -> Iterator[Row]:
    """The rows of one file, with the columns that the entry uses."""
    not_the_file = UpstreamError(
        f"{entry.name} sent something that is not its file, such as a block page. This is not "
        "evidence that no company fits."
    )
    if content[:200].lstrip(b"\xef\xbb\xbf \t\r\n")[:1] in (b"", b"<", b"{", b"["):
        raise not_the_file
    lines = _lines(content, entry)
    header = list(entry.header)
    if not header:
        wanted = [name for name in entry.sources if name != ROWS_OF_COMPANY]
        missing = wanted
        # Excel files often have a title above the names of the columns.
        for line in islice(lines, 15):
            names = [name.strip() for name in line]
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
    last, widest = used[-1][0], 0
    try:
        for line in lines:
            size = len(line)
            widest = max(widest, size)
            row: Row = {
                name: " ".join(line[at].split()) for at, name in used if at < size and line[at]
            }
            if row:
                yield row
    except csv.Error as exc:
        raise UpstreamError(f"{entry.name} sent a file that could not be read") from exc
    if entry.header and widest <= last:
        # Without a line of names only the width of the lines tells a table from other text.
        raise not_the_file


def _fitting_lines(
    files: Sequence[bytes], entry: Directory, asked: Question
) -> tuple[list[Row], int, int | None]:
    parts = table_parts(entry, asked)
    companies = parts.pop("companies", None)
    rows: list[Row] = []
    total = people = 0
    # With several rows for one company, every key and the place of its first row.
    at: dict[tuple[str, ...], int] = {}
    persons: set[tuple[str, ...]] = set()
    every = (row for content in files for row in _table_rows(content, entry))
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


def _join_rows(first: Row, other: Row) -> None:
    """One company that has several rows. A column with different values keeps all of them."""
    for name, value in other.items():
        if name == ROWS_OF_COMPANY:
            first[name] = cast(int, first[name]) + 1
        elif value not in (None, "", first[name]):
            held = first[name]
            known = held if isinstance(held, list) else [held] if held else []
            if value not in known:
                first[name] = [*known, value] if known else value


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


class WebReader(Reader):
    """Pages of a site, one at a time, with a pause between them."""

    # Which list, the page or the site's own link to it, and rows of it that were used already.
    shape = ((int,), (int, str), (int,))

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        super().__init__(settings, http)
        self._locks: dict[str, asyncio.Lock] = {}
        self._next_at: dict[str, float] = {}
        self._pages: dict[str, tuple[float, HttpResult]] = {}

    async def _page(
        self,
        entry: Directory,
        url: str,
        params: Mapping[str, str | int] | None = None,
        *,
        form: bool = False,
    ) -> HttpResult:
        key = f"{url} {sorted((params or {}).items())}"
        async with self._locks.setdefault(entry.host, asyncio.Lock()):
            now = time.monotonic()
            self._pages = {k: held for k, held in self._pages.items() if held[0] > now}
            if key in self._pages:
                return self._pages[key][1]
            if (wait := self._next_at.get(entry.host, now) - now) > 0:
                await asyncio.sleep(wait)
            try:
                if (form or entry.pages.send == "form") and params:
                    result = await self._send(entry, url, params)
                else:
                    result = await self._get(entry, url, params)
            finally:
                self._next_at[entry.host] = time.monotonic() + PAGE_SECONDS
            self._pages[key] = (time.monotonic() + _PAGE_MEMORY_SECONDS, result)
            return result

    async def _send(
        self, entry: Directory, url: str, params: Mapping[str, str | int]
    ) -> HttpResult:
        form = {name: str(value) for name, value in params.items()}
        try:
            result = await self._http.post_form(url, form=form, allowed_hosts=(entry.host,))
        except UnsafeUpstreamURL as exc:
            raise UpstreamError(f"{entry.name} sent us to another site, so it was not read") from (
                exc
            )
        succeed(result, entry)
        return result

    # Which pages a question needs

    def _walks(self, entry: Directory, asked: Question) -> tuple[list[dict[str, str]], set[str]]:
        """The parameter sets to walk one after another, and the parts of the question they send."""
        pages, place = entry.pages, asked.place
        sent = {"industry"}
        fixed: dict[str, str] = {}
        each = dict(pages.each)
        for part, rule in pages.filters.items():
            value = getattr(place, part, None)
            if part == "query" and asked.words:
                # A site may look for the words side by side, so send one and check the rest here.
                value = max(asked.words, key=len) if rule.loose else " ".join(asked.words)
                value = None if rule.loose and len(value) < 3 else value
            if value:
                fixed[rule.param] = _styled(value, part, rule)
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
            for combination in product(*choices.values()):
                walk = fixed | dict(zip(choices, combination, strict=True))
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
            if f"{{{name}}}" in url:
                url = url.replace(f"{{{name}}}", quote(value, safe=""))
            else:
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
        result = await self._page(entry, url, self._item_params(entry))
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
    return BeautifulSoup(result.text, "html.parser")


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
        pages, page = entry.pages, _soup(result)
        if pages.frame is None or page.select_one(pages.frame) is None:
            raise _not_the_list(entry)
        cards = page.select(pages.rows)
        rows = [{name: _picked(card, name, result.url) for name in entry.sources} for card in cards]
        total = _site_total(entry, result, page)
        _agree(entry, total if at == pages.first else 0, 0, rows)
        link = _first_link(page, pages.more, result.url)
        return rows, self._following(entry, at, len(rows), total, link), total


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
    def _parse(
        self, entry: Directory, result: HttpResult, at: JsonValue
    ) -> tuple[list[Row], JsonValue, int | None]:
        reply = self._json(entry, result)
        listed = dig(reply, entry.pages.rows)
        if isinstance(listed, str) and listed.startswith("["):
            with suppress(ValueError):
                listed = json.loads(listed)
        found = _objects(listed, entry)
        total = _site_total(entry, result, reply)
        _agree(entry, total if at == entry.pages.first else 0, 0, found)
        rows = [{name: dig(item, name) for name in entry.sources} for item in found]
        link = plain_text(dig(reply, entry.pages.more)) if entry.pages.more else None
        return rows, self._following(entry, at, len(rows), total, link), total

    @staticmethod
    def _json(entry: Directory, result: HttpResult) -> JsonValue:
        if entry.pages.script is None:
            return result.json()
        script = _soup(result).select_one(entry.pages.script)
        try:
            return cast(JsonValue, json.loads(script.string or "" if script else ""))
        except ValueError as exc:
            raise _not_the_list(entry) from exc

    def _item_params(self, entry: Directory) -> dict[str, str | int]:
        return dict(entry.pages.params)

    def _company(self, entry: Directory, result: HttpResult) -> Row:
        reply = result.json()
        if not isinstance(reply, dict):
            raise _not_the_list(entry)
        return {name: dig(reply, name) for name in entry.sources}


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
    "table_file": TableFile,
    "html_cards": HtmlCards,
    "json_list": JsonList,
    "schema_org": SchemaOrg,
    "wild_apricot": WildApricot,
}
