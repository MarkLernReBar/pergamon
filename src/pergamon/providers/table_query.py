"""One filter language for public tables, compiled to each portal platform's own query syntax.

Agents write ``{"column": "units", "op": "gte", "value": 10}`` everywhere. Values are always
sent as escaped literals and columns as quoted identifiers, so no raw query text passes through.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.errors import InvalidOptions

Scalar = str | int | float | bool
Op = Literal[
    "eq",
    "ne",
    "gt",
    "gte",
    "lt",
    "lte",
    "in",
    "contains",
    "starts_with",
    "is_null",
    "not_null",
]
_COMPARE = {"eq": "=", "ne": "!=", "gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_RANGE = {"gt", "gte", "lt", "lte"}
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T[\d:.]+Z?)?")


class Filter(BaseModel, extra="forbid"):
    column: str = Field(
        min_length=1,
        max_length=120,
        pattern=r"^[^\x00-\x1f`]+$",
        description=(
            "Column ID exactly as datasets.describe returns it. On Socrata portals # stands for "
            "the number in columns such as contact_1_name and contact_2_name."
        ),
    )
    op: Op = Field(
        default="eq",
        description=(
            "eq, ne, gt, gte, lt, lte, in, contains, starts_with, is_null or not_null. "
            "Send a number to compare numerically and an ISO date string to compare dates."
        ),
    )
    value: Scalar | list[Scalar] | None = Field(
        default=None, description="One value, or a list for in. Omit for is_null and not_null."
    )

    @model_validator(mode="after")
    def check_value(self) -> Filter:
        if self.op in ("is_null", "not_null"):
            if self.value is not None:
                raise ValueError(f"{self.op} takes no value")
        elif self.op == "in":
            if not isinstance(self.value, list) or not 1 <= len(self.value) <= 100:
                raise ValueError("in needs a list of 1 to 100 values")
        elif self.value is None or isinstance(self.value, list):
            raise ValueError(f"{self.op} needs one value")
        elif self.op in ("contains", "starts_with") and not (
            isinstance(self.value, str) and self.value.strip()
        ):
            raise ValueError(f"{self.op} needs text")
        for item in self.value if isinstance(self.value, list) else [self.value]:
            if isinstance(item, str) and (len(item) > 300 or "\x00" in item):
                raise ValueError("A filter value is too long")
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("A filter value must be a finite number")
        return self

    @property
    def numeric(self) -> bool:
        """A numeric range. Portals often store numbers as text, which would sort as text."""
        return (
            self.op in _RANGE
            and isinstance(self.value, (int, float))
            and not isinstance(self.value, bool)
        )


def numeric_columns(filters: Iterable[Filter]) -> set[str]:
    return {f.column for f in filters if f.numeric}


def _values(item: Filter) -> list[Scalar]:
    if isinstance(item.value, list):
        return item.value
    return [] if item.value is None else [item.value]


# ------------------------------------------------------- Rows counted by their values

COUNT = "row_count"


class Grouping(BaseModel, frozen=True):
    """Count rows by the values of some columns, and add up others."""

    columns: tuple[str, ...]
    sums: tuple[str, ...] = ()
    min_count: int = 1
    order_by: str = COUNT
    descending: bool = True

    @property
    def totals(self) -> dict[str, str]:
        """The column to add up, by the name it gets in the answer."""
        return {f"sum_{name}": name for name in self.sums}

    @model_validator(mode="after")
    def check_order(self) -> Grouping:
        held = [*self.columns, COUNT, *self.totals]
        if self.order_by not in held:
            raise ValueError(f"With group_by, order_by is one of {', '.join(held)}")
        return self


def number_forms(pattern: str, columns: Iterable[str]) -> set[str]:
    """The numbers that a pattern such as contact_#_name takes in these columns."""
    before, _, after = pattern.partition("#")
    wanted = re.compile(rf"{re.escape(before)}(\d+){re.escape(after)}")
    return {match[1] for name in columns if (match := wanted.fullmatch(name))}


def _amount(value: object) -> float:
    number = _number(value)
    return number if number is not None and math.isfinite(number) else 0.0


def merge_groups(
    rows: Iterable[Mapping[str, JsonValue]], by: Grouping
) -> list[dict[str, JsonValue]]:
    """Add up groups that were counted apart. Rows without a count stand for themselves."""
    held: dict[str, dict[str, JsonValue]] = {}
    for row in rows:
        values = {name: row.get(name) for name in by.columns}
        group = held.setdefault(json.dumps(values, sort_keys=True), {**values, COUNT: 0})
        count = _amount(row.get(COUNT, 1))
        group[COUNT] = int(_amount(group[COUNT]) + count)
        for total, name in by.totals.items():
            group[total] = _amount(group.get(total)) + _amount(row.get(total, row.get(name)))
    return [group for group in held.values() if _amount(group[COUNT]) >= by.min_count]


# ---------------------------------------------------------------- Socrata (SoQL)


def _soql_column(name: str) -> str:
    if not re.fullmatch(r":?[@a-zA-Z_][a-zA-Z0-9_@:]*", name):
        raise InvalidOptions(
            f"{name!r} is not a column ID on this portal. Use the IDs from datasets.describe."
        )
    return f"`{name}`"


def _soql_literal(value: Scalar) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + value.replace("'", "''") + "'"


def soql_where(filters: Iterable[Filter]) -> str:
    parts = []
    for item in filters:
        col = _soql_column(item.column)
        values = [_soql_literal(v) for v in _values(item)]
        if item.op == "is_null":
            parts.append(f"{col} IS NULL")
        elif item.op == "not_null":
            parts.append(f"{col} IS NOT NULL")
        elif item.op == "in":
            parts.append(f"{col} in({','.join(values)})")
        elif item.op in ("contains", "starts_with"):
            parts.append(f"{item.op}(upper({col}),upper({values[0]}))")
        else:
            cast = "::number" if item.numeric else ""
            parts.append(f"{col}{cast} {_COMPARE[item.op]} {values[0]}")
    return " AND ".join(parts)


def soql_select(columns: Iterable[str]) -> str:
    return ",".join(_soql_column(c) for c in columns)


def soql_order(column: str, descending: bool, numeric: bool) -> str:
    # Blank cells sort first in descending order unless told otherwise.
    cast = "::number" if numeric else ""
    return f"{_soql_column(column)}{cast} {'DESC' if descending else 'ASC'} NULL LAST"


def soql_group(by: Grouping) -> dict[str, str | int]:
    """The parameters that count rows by value. A blank cell is a group of its own."""
    columns = soql_select(by.columns)
    parts = [columns, f"count(*) as {COUNT}"]
    parts += [f"sum({_soql_column(name)}::number) as {total}" for total, name in by.totals.items()]
    out: dict[str, str | int] = {
        "$select": ",".join(parts),
        "$group": columns,
        "$order": f"{soql_order(by.order_by, by.descending, False)},{columns}",
    }
    if by.min_count > 1:
        out["$having"] = f"{COUNT} >= {by.min_count}"
    return out


# Version 3 holds the connection open while it works, and large tables take a while.
SODA3_TIMEOUT_SECONDS = 50.0


def soda3_body(params: Mapping[str, str | int]) -> dict[str, JsonValue]:
    """Turn the older URL parameters into one query for Socrata's version 3 address.

    Version 3 only answers requests that carry an app token, and some publishers now refuse
    the older address even when a token is sent.
    """
    query = f"SELECT {params.get('$select', '*')}"
    for name, clause in (
        ("$where", "WHERE"),
        ("$group", "GROUP BY"),
        ("$having", "HAVING"),
        ("$order", "ORDER BY"),
        ("$limit", "LIMIT"),
    ):
        if params.get(name):
            query += f" {clause} {params[name]}"
    if params.get("$offset"):
        query += f" OFFSET {params['$offset']}"
    return {"query": query, "includeSystem": False, "includeSynthetic": False}


# ----------------------------------------------------------- Opendatasoft (ODSQL)


def _ods_column(name: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_]+", name):
        raise InvalidOptions(
            f"{name!r} is not a column ID on this portal. Use the IDs from datasets.describe."
        )
    return f"`{name}`"


def _ods_literal(value: Scalar, *, date: bool = False) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if date and _ISO_DATE.fullmatch(value):
        return f"date'{value}'"
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def odsql_where(filters: Iterable[Filter], search: str | None = None) -> str:
    parts = [f"search({_ods_literal(search)})"] if search else []
    for item in filters:
        col = _ods_column(item.column)
        values = [_ods_literal(v, date=item.op in _RANGE) for v in _values(item)]
        if item.op == "is_null":
            parts.append(f"{col} is null")
        elif item.op == "not_null":
            parts.append(f"{col} is not null")
        elif item.op == "in":
            parts.append(f"{col} in ({','.join(values)})")
        elif item.op == "contains":
            parts.append(f"search({col},{values[0]})")
        elif item.op == "starts_with":
            parts.append(f"startswith({col},{values[0]})")
        else:
            parts.append(f"{col} {_COMPARE[item.op]} {values[0]}")
    return " and ".join(parts)


def odsql_select(columns: Iterable[str]) -> str:
    return ",".join(_ods_column(c) for c in columns)


def odsql_order(column: str, descending: bool) -> str:
    return f"{_ods_column(column)} {'desc' if descending else 'asc'}"


def odsql_group(by: Grouping) -> dict[str, str]:
    parts = [f"count(*) as {COUNT}"]
    parts += [f"sum({_ods_column(name)}) as {total}" for total, name in by.totals.items()]
    return {
        "select": ",".join(parts),
        "group_by": odsql_select(by.columns),
        "order_by": odsql_order(by.order_by, by.descending),
    }


# ------------------------------------------------- Rows already read, no query API


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value) if isinstance(value, (int, float, str)) else None
    except ValueError:
        return None


def row_matches(row: Mapping[str, object], filters: Iterable[Filter]) -> bool:
    """Apply the same filters to a row in memory. A missing column never matches a value."""
    for item in filters:
        cell = row.get(item.column)
        empty = cell is None or cell == ""
        if item.op in ("is_null", "not_null"):
            if empty != (item.op == "is_null"):
                return False
            continue
        if empty:
            return False
        if item.op in ("eq", "ne", "in"):
            texts = {str(v) for v in _values(item)}
            numbers = {_number(v) for v in _values(item) if not isinstance(v, str)} - {None}
            same = str(cell) in texts or _number(cell) in numbers
            if same == (item.op == "ne"):
                return False
        elif item.op in ("contains", "starts_with"):
            text, part = str(cell).casefold(), str(item.value).casefold()
            if not (part in text if item.op == "contains" else text.startswith(part)):
                return False
        else:
            left: float | str | None = _number(cell) if item.numeric else str(cell)
            right: float | str | None = _number(item.value) if item.numeric else str(item.value)
            if left is None or right is None or not _ordered(item.op, left, right):
                return False
    return True


def _ordered(op: str, left: float | str, right: float | str) -> bool:
    if isinstance(left, str) != isinstance(right, str):
        return False
    sign = (left > right) - (left < right)  # type: ignore[operator]
    return {"gt": sign > 0, "gte": sign >= 0, "lt": sign < 0, "lte": sign <= 0}[op]


def sort_rows(
    rows: list[dict[str, JsonValue]], column: str, descending: bool
) -> list[dict[str, JsonValue]]:
    """Numbers in number order, then text, with blanks last either way."""
    filled = [r for r in rows if r.get(column) not in (None, "")]
    blank = [r for r in rows if r.get(column) in (None, "")]
    if all(_number(r[column]) is not None for r in filled):
        filled.sort(key=lambda r: _number(r[column]) or 0.0, reverse=descending)
    else:
        filled.sort(key=lambda r: str(r[column]), reverse=descending)
    return filled + blank


# ------------------------------------------------------------ DuckDB, local files


def duckdb_where(filters: Iterable[Filter]) -> tuple[str, list[Scalar]]:
    """Conditions with bound values, for a local file whose columns are all text."""
    parts: list[str] = []
    bound: list[Scalar] = []
    for item in filters:
        col = _pg_identifier(item.column)
        if item.op == "is_null":
            parts.append(f"{col} IS NULL")
        elif item.op == "not_null":
            parts.append(f"{col} IS NOT NULL")
        elif item.op == "in":
            values = _values(item)
            parts.append(f"{col} IN ({','.join('?' * len(values))})")
            bound += values
        elif item.op in ("contains", "starts_with"):
            parts.append(f"{item.op}(upper({col}), upper(?))")
            bound += _values(item)
        else:
            left = f"TRY_CAST({col} AS DOUBLE)" if item.numeric else col
            parts.append(f"{left} {_COMPARE[item.op]} ?")
            bound += _values(item)
    return " AND ".join(parts), bound


# ------------------------------------------------------------------ CKAN datastore


def _pg_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _pg_literal(value: Scalar) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + value.replace("'", "''") + "'"


def ckan_exact(filters: Iterable[Filter]) -> str | None:
    """The datastore_search filters object, or None when a filter needs SQL."""
    exact: dict[str, list[Scalar]] = {}
    for item in filters:
        if item.op not in ("eq", "in") or item.column in exact:
            return None
        exact[item.column] = _values(item)
    return json.dumps(exact, ensure_ascii=False)


# Without an order a portal can send one row on two pages and another one on none. Every table has
# a row number under these names.
SOCRATA_ROW_ID = ":id"
CKAN_ROW_ID = '"_id"'


def next_offset(offset: int, sent: int, total: int | None, asked: int, most: int) -> str | None:
    """Where the next page starts, or nothing when the list ends or no option reaches further.

    A portal can send fewer rows than asked and still hold more, and its count can be too high.
    """
    end = offset + sent
    more = end < total if total is not None else sent >= asked
    return str(end) if sent and more and end <= most else None


def window_note(
    offset: int, sent: int, total: int | None, following: str | None, most: int
) -> dict[str, JsonValue]:
    """What a reader must know past the end of the list, or at the end of what can be paged."""
    if not sent and offset:
        held = f" There are {total:,} in all." if total is not None else ""
        return {"note": f"This offset is past the last row, so the page is empty.{held}"}
    if sent and total is not None and following is None and offset + sent < total:
        return {
            "note": f"Paging stops after {most:,} results and {total:,} fit. Narrow the search to "
            "see the rest."
        }
    return {}


def ckan_sql(
    resource_id: str,
    filters: Iterable[Filter],
    *,
    select: list[str] | None,
    order_by: str | None,
    descending: bool,
    limit: int,
    offset: int,
) -> str:
    """One read-only SELECT on one resource. CKAN also enforces read-only access."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", resource_id):
        raise InvalidOptions("The publisher returned an invalid resource ID")
    columns = ",".join(_pg_identifier(c) for c in select) if select else "*"
    sql = f"SELECT {columns} FROM {_pg_identifier(resource_id)}"
    if where := ckan_where(filters):
        sql += f" WHERE {where}"
    if order_by:
        direction = "DESC" if descending else "ASC"
        sql += f" ORDER BY {_pg_identifier(order_by)} {direction} NULLS LAST,{CKAN_ROW_ID}"
    else:
        sql += f" ORDER BY {CKAN_ROW_ID}"
    return f"{sql} LIMIT {limit} OFFSET {offset}"


def ckan_group_sql(
    resource_id: str, filters: Iterable[Filter], by: Grouping, *, limit: int, offset: int
) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", resource_id):
        raise InvalidOptions("The publisher returned an invalid resource ID")
    columns = ",".join(_pg_identifier(name) for name in by.columns)
    parts = [columns, f"count(*) AS {COUNT}"]
    parts += [
        f"sum({_pg_identifier(name)}::numeric) AS {_pg_identifier(total)}"
        for total, name in by.totals.items()
    ]
    sql = f"SELECT {','.join(parts)} FROM {_pg_identifier(resource_id)}"
    if where := ckan_where(filters):
        sql += f" WHERE {where}"
    sql += f" GROUP BY {columns}"
    if by.min_count > 1:
        sql += f" HAVING count(*) >= {by.min_count}"
    direction = "DESC" if by.descending else "ASC"
    sql += f" ORDER BY {_pg_identifier(by.order_by)} {direction} NULLS LAST,{columns}"
    return f"{sql} LIMIT {limit} OFFSET {offset}"


def ckan_where(filters: Iterable[Filter]) -> str:
    parts = []
    for item in filters:
        col = _pg_identifier(item.column)
        values = [_pg_literal(v) for v in _values(item)]
        if item.op == "is_null":
            parts.append(f"{col} IS NULL")
        elif item.op == "not_null":
            parts.append(f"{col} IS NOT NULL")
        elif item.op == "in":
            parts.append(f"{col} IN ({','.join(values)})")
        elif item.op in ("contains", "starts_with"):
            text = re.sub(r"([\\%_])", r"\\\1", str(item.value))
            pattern = f"%{text}%" if item.op == "contains" else f"{text}%"
            parts.append(f"{col} ILIKE {_pg_literal(pattern)}")
        else:
            parts.append(f"{col} {_COMPARE[item.op]} {values[0]}")
    return " AND ".join(parts)
