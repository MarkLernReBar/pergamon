"""Independent publishers with fixed HTTPS origins and a shared dataset search contract."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import lru_cache
from importlib import resources
from typing import Literal
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, Field, JsonValue, TypeAdapter, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import (
    InvalidOptions,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway, HttpResult, count_reads, ensure_success, replaceable
from pergamon.primitive_utils import as_list, stable_id, string_value
from pergamon.primitives import Dataset, Distribution, Entity, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.table_query import (
    CKAN_ROW_ID,
    COUNT,
    SOCRATA_ROW_ID,
    SODA3_TIMEOUT_SECONDS,
    Filter,
    Grouping,
    ckan_exact,
    ckan_group_sql,
    ckan_sql,
    merge_groups,
    next_offset,
    number_forms,
    numeric_columns,
    odsql_group,
    odsql_order,
    odsql_select,
    odsql_where,
    row_matches,
    soda3_body,
    soql_group,
    soql_order,
    soql_select,
    soql_where,
    sort_rows,
    window_note,
)
from pergamon.providers.utils import as_list as require_list
from pergamon.providers.utils import as_object, identified, optional_int


class DescribeQuery(BaseModel, extra="forbid"):
    dataset_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,150}$")


class RowQuery(BaseModel, extra="forbid"):
    dataset_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,150}$")
    resource_id: str | None = Field(
        default=None,
        pattern=r"^[a-zA-Z0-9_-]{1,150}$",
        description="CKAN only. Pick one table from datasets.describe. Default: the first.",
    )
    search: str | None = Field(
        default=None, min_length=1, max_length=200, description="Words to find in any column."
    )
    filters: list[Filter] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Conditions that must all match, such as "
            '[{"column": "issue_date", "op": "gte", "value": "2026-12-01"}].'
        ),
    )
    select: list[str] | None = Field(
        default=None, min_length=1, max_length=60, description="Column IDs to return. Default: all."
    )
    group_by: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=5,
        description=(
            'Count rows by the values of these columns, such as ["contractor"], largest count '
            "first. Each record then has these columns and row_count."
        ),
    )
    sum_columns: list[str] = Field(
        default_factory=list,
        max_length=3,
        description="With group_by, number columns to add up. Each comes back as sum_COLUMN.",
    )
    min_count: int = Field(
        default=1, ge=1, le=1_000_000, description="With group_by, the fewest rows in a group."
    )
    order_by: str | None = Field(default=None, min_length=1, max_length=120)
    descending: bool = False
    include_total: bool = Field(
        default=False,
        description="Count every matching row. Socrata portals need one more request.",
    )
    limit: int = Field(default=5, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=1_000_000)

    @model_validator(mode="after")
    def check_group(self) -> RowQuery:
        if self.group_by is None:
            if self.sum_columns or self.min_count > 1:
                raise ValueError("sum_columns and min_count need group_by")
        elif self.select:
            raise ValueError("With group_by, leave out select. The grouped columns are returned")
        else:
            _ = self.grouping  # Checks order_by.
        return self

    @property
    def grouping(self) -> Grouping | None:
        if self.group_by is None:
            return None
        return Grouping(
            columns=tuple(dict.fromkeys(self.group_by)),
            sums=tuple(dict.fromkeys(self.sum_columns)),
            min_count=self.min_count,
            order_by=self.order_by or COUNT,
            descending=self.descending or self.order_by is None,
        )

    @property
    def patterns(self) -> list[str]:
        """Columns with # in place of a number."""
        names = [f.column for f in self.filters] + (self.group_by or []) + self.sum_columns
        return sorted({name for name in names if "#" in name})


class Publisher(BaseModel, frozen=True, extra="forbid"):
    base: str = Field(pattern=r"^https://[a-z0-9-]+(\.[a-z0-9-]+)*\.[a-z]{2,}(/[a-zA-Z0-9_-]+)*$")
    name: str = Field(min_length=1)
    country: str = Field(min_length=1)
    sample: str | None = None
    platform: Literal["ckan", "socrata", "opendatasoft", "dataverse"]

    @property
    def host(self) -> str:
        return urlsplit(self.base).netloc

    @property
    def id(self) -> str:
        return "portal-" + self.host.replace(".", "-")


class CatalogQuery(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Dataset keywords in the publisher's language. Omit to browse.",
    )
    limit: int = Field(default=5, ge=1, le=25)
    offset: int = Field(default=0, ge=0, le=9999)

    @model_validator(mode="after")
    def check_window(self) -> CatalogQuery:
        if self.offset + self.limit > 10000:
            raise ValueError("Refine the search beyond the first 10,000 hits")
        return self


@lru_cache
def publishers() -> tuple[Publisher, ...]:
    path = resources.files("pergamon.data").joinpath("publishers.json")
    return TypeAdapter(tuple[Publisher, ...]).validate_json(path.read_bytes())


def _text(value: JsonValue) -> str | None:
    if isinstance(value, dict):
        value = value.get("en") or next(iter(value.values()), None)
    return string_value(value)


def _link(value: JsonValue) -> str | None:
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        return value
    return None


JsonDict = dict[str, JsonValue]
_SCAN_PAGE = 10_000
_SCAN_LIMIT = 50_000
_MOST_GROUPS = 50_000
_MOST_ODS_GROUPS = 20_000
_MOST_NUMBERS = 20
# The last offset that records.query takes, and the last dataset or row that a search reaches.
_LAST_ROW = 1_000_000
_LAST_HIT = 10_000
_MOST_TEXT = 10_000
_MOST_COLUMN_TEXT = 600


def _description(value: JsonValue, most: int) -> JsonDict:
    """The publisher's wording as plain text. It often holds the codes that a column uses, so a
    text that is cut says how long the whole one is."""
    text = " ".join(re.sub(r"<[^>]+>", " ", _text(value) or "").split())
    said: JsonDict = {"description": text[:most] or None}
    if len(text) > most:
        said["description_length"] = len(text)
    return said


def _column(name: str, kind: JsonValue, label: JsonValue, raw: JsonDict) -> JsonDict:
    """Keep the ID for filters, plus the wording that says what the column means."""
    column: JsonDict = {"id": name, "type": string_value(kind)}
    title = _text(label)
    if title and title != name:
        column["label"] = title
    note = _description(raw.get("description") or raw.get("notes"), _MOST_COLUMN_TEXT)
    if note["description"]:
        column |= note
    return column


def _total(payload: JsonValue) -> int | None:
    rows = require_list(payload)
    value = as_object(rows[0]).get("total") if rows else None
    return int(value) if isinstance(value, str) and value.isdigit() else optional_int(value)


def _whole(value: JsonValue) -> int:
    number = _plain_number(value)
    if number is None or number < 0:
        raise UpstreamError("The portal sent a group with a count that is no number")
    return int(number)


def _plain_number(value: JsonValue) -> int | float | None:
    try:
        number = float(value) if isinstance(value, (int, float, str)) else None
    except ValueError:
        return None
    if number is None or not math.isfinite(number):
        return None
    return int(number) if number == int(number) else number


def _group_label(row: JsonDict, by: Grouping) -> str:
    values = ", ".join(str(row[name]) for name in by.columns if row.get(name) not in (None, ""))
    return f"{values or 'blank'}: {row[COUNT]} rows"


def _reason(response: HttpResult) -> str | None:
    """The publisher's own explanation, such as an unknown column."""
    try:
        body = response.json()
    except (UpstreamError, ValueError):
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    message = body.get("message")
    if message is None and isinstance(error, dict):
        message = error.get("message") or error.get("query") or error.get("info")
    if isinstance(message, list):
        message = next(iter(message), None)
    return " ".join(message.split())[:200] if isinstance(message, str) and message else None


class PortalAdapter(SourceAdapter):
    def __init__(
        self,
        http: HttpGateway,
        publisher: Publisher,
        *,
        timeout_seconds: float | None = None,
        socrata_app_token: str | None = None,
    ) -> None:
        self.http = http
        self.publisher = publisher
        self._timeout_seconds = timeout_seconds
        self._token = socrata_app_token if publisher.platform == "socrata" else None
        self.provider_id = publisher.id
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        pub = self.publisher
        return ProviderDescriptor(
            id=pub.id,
            name=pub.name,
            homepage=pub.base,
            attribution=pub.name,
            description=f"{pub.country} · {pub.platform} dataset catalog at {pub.host}.",
            license="Check the license on each dataset before reuse.",
            capabilities=(
                CapabilityDescriptor(
                    id="datasets.search",
                    summary=f"Search {pub.name} ({pub.country}) for dataset metadata and links.",
                    input_model=CatalogQuery,
                ),
            )
            + (
                (
                    CapabilityDescriptor(
                        id="datasets.describe",
                        summary="List one dataset's columns, types, row count and update date.",
                        input_model=DescribeQuery,
                    ),
                    CapabilityDescriptor(
                        id="records.query",
                        summary=(
                            "Filter, sort and count public rows by dataset ID, or count them by "
                            "the values of a column, such as permits by contractor."
                        ),
                        input_model=RowQuery,
                    ),
                )
                if pub.sample
                else ()
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {cap.id for cap in self.descriptor.capabilities}

    async def _read(self, url: str, params: Mapping[str, str | int] | None = None) -> HttpResult:
        """Read one page and turn a publisher refusal into something an agent can act on."""
        pub = self.publisher
        token = {"X-App-Token": self._token} if self._token else None
        # Some Socrata publishers refuse the older address even with a token. Version 3 takes it.
        table = re.fullmatch(rf"{re.escape(pub.base)}/resource/([a-z0-9-]+)\.json", url)
        if "$q" in (params or {}):
            table = None
        with count_reads() as tried:
            response = await self.http.get(
                url,
                params=params,
                headers=token,
                allowed_hosts=(pub.host,),
                timeout_seconds=self._timeout_seconds,
            )
            refused = response.status_code == 429 and token and table
            if refused:
                tried.failed = 0  # The other address gives the same rows and counts for itself.
        if refused and table:
            response = await self.http.post_json(
                f"{pub.base}/api/v3/views/{table[1]}/query.json",
                json_body=soda3_body(params or {}),
                headers=token,
                allowed_hosts=(pub.host,),
                timeout_seconds=SODA3_TIMEOUT_SECONDS,
            )
        try:
            ensure_success(response, provider=pub.id)
        except UpstreamRateLimited as exc:
            if pub.platform == "socrata" and not self._token:
                raise UpstreamRateLimited(
                    f"{pub.host} is limiting anonymous requests. Wait, or set a free Socrata "
                    "app token in PERGAMON_SOCRATA_APP_TOKEN",
                    retry_after=int(exc.headers["Retry-After"])
                    if "Retry-After" in exc.headers
                    else None,
                    upstream_status=429,
                    details={"free_token_help": "https://dev.socrata.com/docs/app-tokens"},
                ) from exc
            raise
        except UpstreamRejected as exc:
            if reason := _reason(response):
                raise UpstreamRejected(
                    f"{pub.id} returned HTTP {response.status_code}: {reason}",
                    upstream_status=response.status_code,
                    headers=exc.headers,
                ) from exc
            raise
        return response

    async def _ckan(self, action: str, params: dict[str, str | int]) -> tuple[HttpResult, JsonDict]:
        response = await self._read(f"{self.publisher.base}/api/3/action/{action}", params)
        envelope = as_object(response.json(), context="CKAN response")
        if envelope.get("success") is not True:
            raise UpstreamError(
                "CKAN package lookup failed"
                if action == "package_show"
                else "CKAN datastore query failed"
            )
        return response, as_object(envelope.get("result"), context="CKAN result")

    async def _scan(
        self, resource_id: str, opts: RowQuery
    ) -> tuple[HttpResult, JsonDict, JsonDict]:
        """Filter rows here when the portal cannot, and say how much of the table was read."""
        needed = {f.column for f in opts.filters} | ({opts.order_by} if opts.order_by else set())
        params: dict[str, str | int] = {"resource_id": resource_id, "limit": _SCAN_PAGE}
        if opts.select:
            params["fields"] = ",".join(dict.fromkeys([*opts.select, *sorted(needed)]))
        # Exact filters still run at the publisher, so only the rest needs reading.
        exact = [f for f in opts.filters if f.op in ("eq", "in")]
        if exact and (sent := ckan_exact(exact)):
            params["filters"] = sent
        rows: list[JsonDict] = []
        read, size = 0, None
        while True:
            response, result = await self._ckan("datastore_search", {**params, "offset": read})
            columns = {
                string_value(f.get("id"))
                for f in as_list(result.get("fields")) or []
                if isinstance(f, dict)
            }
            page = [as_object(r) for r in require_list(result.get("records"))]
            columns = columns or {name for row in page for name in row}
            # A misspelled column would match nothing and look like an honest empty answer.
            if columns and (unknown := needed - columns):
                raise InvalidOptions(
                    f"No such column: {', '.join(sorted(unknown))}",
                    details={"columns": list(sorted(c for c in columns if c)[:80])},
                )
            read += len(page)
            size = optional_int(result.get("total"))
            rows += [r for r in page if row_matches(r, opts.filters)]
            # Without a total, only an empty page shows where the table ends.
            if not page or (size is not None and read >= size) or read >= _SCAN_LIMIT:
                break
        complete = not page if size is None else read >= size
        size = read if size is None and complete else size
        if opts.order_by:
            rows = sort_rows(rows, opts.order_by, opts.descending)
        window: list[JsonValue] = [
            {k: v for k, v in r.items() if not opts.select or k in opts.select}
            for r in rows[opts.offset : opts.offset + opts.limit]
        ]
        note = "This portal cannot run these filters, so Pergamon read the rows and filtered them."
        if not complete:
            note += " Only part of the table was read, so rows can be missing. Add an eq filter."
        scan: JsonDict = {"rows_read": read, "rows_in_table": size, "complete": complete}
        # A partial read cannot give a total.
        total = len(rows) if complete else None
        return response, {"records": window, "total": total}, {**scan, "note": note}

    async def _tables(self, dataset_id: str) -> tuple[HttpResult, JsonDict, list[JsonDict]]:
        """Read a CKAN package and the resources whose rows can be queried."""
        response, package = await self._ckan("package_show", {"id": dataset_id})
        tables = [
            as_object(raw)
            for raw in require_list(package.get("resources"), context="CKAN resources")
            if isinstance(raw, dict)
            and raw.get("datastore_active") is True
            and string_value(raw.get("id"))
        ]
        return response, package, tables

    async def _describe(self, dataset_id: str) -> AdapterResult:
        pub = self.publisher
        columns: list[JsonValue] = []
        data: JsonDict = {"dataset_id": dataset_id}
        urls: list[str] = []
        if pub.platform == "socrata":
            response = await self._read(f"{pub.base}/api/views/{dataset_id}.json")
            urls.append(response.url)
            view = identified(as_object(response.json()), "id", "name", context="The dataset page")
            for raw in require_list(view.get("columns"), context="the dataset's columns"):
                col = as_object(raw)
                if name := string_value(col.get("fieldName")):
                    columns.append(_column(name, col.get("dataTypeName"), col.get("name"), col))
            epoch = view.get("rowsUpdatedAt")
            updated = (
                datetime.fromtimestamp(epoch, UTC).date().isoformat()
                if isinstance(epoch, int)
                else None
            )
            count = await self._read(
                f"{pub.base}/resource/{dataset_id}.json", {"$select": "count(*) as total"}
            )
            urls.append(count.url)
            data |= {
                "title": string_value(view.get("name")),
                **_description(view.get("description"), _MOST_TEXT),
                "license": _text(as_object(view.get("license") or {}).get("name")),
                "updated": updated,
                "row_count": _total(count.json()),
            }
            title = string_value(view.get("name")) or dataset_id
        elif pub.platform == "opendatasoft":
            response = await self._read(
                f"{pub.base}/api/explore/v2.1/catalog/datasets/{dataset_id}"
            )
            urls.append(response.url)
            row = as_object(response.json())
            for raw in require_list(row.get("fields"), context="the dataset's columns"):
                col = as_object(raw)
                if name := string_value(col.get("name")):
                    columns.append(_column(name, col.get("type"), col.get("label"), col))
            meta = as_object(as_object(row.get("metas") or {}).get("default") or {})
            title = _text(meta.get("title")) or dataset_id
            data |= {
                "title": title,
                **_description(meta.get("description"), _MOST_TEXT),
                "license": _text(meta.get("license")),
                "updated": string_value(meta.get("data_processed") or meta.get("modified")),
                "row_count": optional_int(meta.get("records_count")),
            }
        elif pub.platform == "ckan":
            response, package, tables = await self._tables(dataset_id)
            urls.append(response.url)
            title = _text(package.get("title")) or dataset_id
            if tables:
                key = str(tables[0]["id"])
                rows, result = await self._ckan(
                    "datastore_search", {"resource_id": key, "limit": 0}
                )
                urls.append(rows.url)
                for raw in require_list(result.get("fields"), context="the table's columns"):
                    col = as_object(raw)
                    if (name := string_value(col.get("id"))) and name != "_id":
                        info = as_object(col.get("info") or {})
                        columns.append(_column(name, col.get("type"), info.get("label"), info))
                data |= {"resource_id": key, "row_count": optional_int(result.get("total"))}
            data |= {
                "title": title,
                **_description(package.get("notes"), _MOST_TEXT),
                "license": _text(package.get("license_title")),
                "updated": string_value(package.get("metadata_modified")),
                "tables": [
                    {"resource_id": str(t["id"]), "name": _text(t.get("name"))} for t in tables
                ],
            }
        else:
            raise UpstreamError("No record reader for this publisher")
        data["columns"] = columns
        return AdapterResult(
            data=data,
            primitives=[
                Dataset(
                    id=stable_id(pub.id, dataset_id),
                    provider=pub.id,
                    title=title[:300],
                    name=title[:300],
                    url=urls[0],
                    identifiers={"dataset_id": dataset_id},
                    publisher=pub.name,
                    attributes={k: v for k, v in data.items() if not k.startswith("description")},
                )
            ],
            source_urls=urls,
            upstream_status=response.status_code,
        )

    async def _ckan_table(self, opts: RowQuery) -> str:
        """The table to read in a CKAN dataset."""
        _, _, tables = await self._tables(opts.dataset_id)
        keys = [str(t["id"]) for t in tables]
        if not keys:
            raise UpstreamError("Dataset has no datastore resource")
        if opts.resource_id and opts.resource_id not in keys:
            raise InvalidOptions(
                "That resource has no queryable rows in this dataset",
                details={"resource_ids": list(keys)},
            )
        return opts.resource_id or keys[0]

    async def _numbers(self, opts: RowQuery, notes: list[str]) -> list[str]:
        """The numbers that # stands for in this table. A note says so when some are not used."""
        response = await self._read(f"{self.publisher.base}/api/views/{opts.dataset_id}.json")
        view = as_object(response.json(), context="The dataset page")
        columns = [
            name
            for raw in require_list(view.get("columns"), context="the dataset's columns")
            if (name := string_value(as_object(raw).get("fieldName")))
        ]
        held = [number_forms(pattern, columns) for pattern in opts.patterns]
        numbers = sorted(set.intersection(*held), key=int)
        if not numbers:
            raise InvalidOptions(
                f"No number fits # in every one of {', '.join(opts.patterns)}",
                details={"columns": list(sorted(columns)[:200])},
            )
        if len(numbers) > _MOST_NUMBERS:
            notes.append(
                f"{len(numbers)} columns fit #. Only the first {_MOST_NUMBERS} were searched, so "
                "rows can be missing."
            )
        return numbers[:_MOST_NUMBERS]

    async def _in_order(
        self, url: str, params: dict[str, str | int], notes: list[str]
    ) -> HttpResult:
        """Read a page of rows. The row ID decides between equal rows, so pages fit together."""
        order = params.get("$order")
        whole = f"{order},{SOCRATA_ROW_ID}" if order else SOCRATA_ROW_ID
        try:
            return await self._read(url, {**params, "$order": whole})
        except UpstreamRejected as exc:
            if SOCRATA_ROW_ID not in exc.message:
                raise
        notes.append(
            "This table has no row IDs, so its order is not fixed. Set order_by to a column "
            "without repeated values before you read several pages."
        )
        return await self._read(url, params)

    async def _soql_where(self, opts: RowQuery, notes: list[str]) -> str:
        """The conditions. Those with # must fit together for at least one number."""
        plain = [f for f in opts.filters if "#" not in f.column]
        numbered = [f for f in opts.filters if "#" in f.column]
        if not numbered:
            return soql_where(plain)
        choices = [
            soql_where(
                f.model_copy(update={"column": f.column.replace("#", number)}) for f in numbered
            )
            for number in await self._numbers(opts, notes)
        ]
        either = " OR ".join(f"({one})" for one in choices)
        return " AND ".join(filter(None, (soql_where(plain), f"({either})")))

    async def _groups(self, opts: RowQuery, by: Grouping) -> AdapterResult:
        """Count rows by value at the publisher, or here when it cannot."""
        pub = self.publisher
        key = opts.dataset_id
        urls: list[str] = []
        data: JsonDict = {"dataset_id": key, "group_by": list(by.columns)}
        notes = ["Each record is a group of rows. row_count is the number of rows in it."]
        # One group more than asked shows whether another page exists.
        window: list[JsonDict]
        ready = False
        if pub.platform == "socrata":
            url = f"{pub.base}/resource/{key}.json"
            if opts.patterns:
                found: list[JsonDict] = []
                numbers = await self._numbers(opts, notes)
                data["truncated"] = len(notes) > 1
                for number in numbers:
                    names = {p: p.replace("#", number) for p in opts.patterns}
                    one = by.model_copy(
                        update={
                            "columns": tuple(names.get(c, c) for c in by.columns),
                            "sums": tuple(names.get(c, c) for c in by.sums),
                            "min_count": 1,
                            "order_by": COUNT,
                            "descending": True,
                        }
                    )
                    params = soql_group(one) | {"$limit": _MOST_GROUPS}
                    filters = [
                        f.model_copy(update={"column": names.get(f.column, f.column)})
                        for f in opts.filters
                    ]
                    if filters:
                        params["$where"] = soql_where(filters)
                    if opts.search:
                        params["$q"] = opts.search
                    response = await self._read(url, params)
                    urls.append(response.url)
                    rows = require_list(response.json())
                    if len(rows) >= _MOST_GROUPS:
                        raise InvalidOptions(
                            f"This makes more than {_MOST_GROUPS:,} groups. Add a filter"
                        )
                    for raw in rows:
                        row = as_object(raw)
                        renamed: JsonDict = {COUNT: row.get(COUNT)}
                        for name, column in zip(by.columns, one.columns, strict=True):
                            renamed[name] = row.get(column)
                        for name, column in zip(by.sums, one.sums, strict=True):
                            renamed[f"sum_{name}"] = row.get(f"sum_{column}")
                        # An unused column is blank in most rows and says nothing.
                        if any(renamed[n] is not None for n in by.columns if "#" in n):
                            found.append(renamed)
                window = merge_groups(found, by)
                notes.append(
                    f"# stands for the numbers {numbers[0]} to {numbers[-1]}. A row that names one "
                    "value in two of these columns counts twice."
                )
            else:
                params = soql_group(by) | {"$limit": opts.limit + 1, "$offset": opts.offset}
                if opts.filters:
                    params["$where"] = soql_where(opts.filters)
                if opts.search:
                    params["$q"] = opts.search
                response = await self._read(url, params)
                urls.append(response.url)
                window = [as_object(row) for row in require_list(response.json())]
                ready = True
        elif pub.platform == "opendatasoft":
            url = f"{pub.base}/api/explore/v2.1/catalog/datasets/{key}/records"
            asked: dict[str, str | int] = {**odsql_group(by), "limit": _MOST_ODS_GROUPS}
            if where := odsql_where(opts.filters, opts.search):
                asked["where"] = where
            response = await self._read(url, asked)
            urls.append(response.url)
            rows = require_list(as_object(response.json()).get("results"))
            if len(rows) >= _MOST_ODS_GROUPS:
                notes.append(f"Only the first {_MOST_ODS_GROUPS:,} groups were read.")
                data["truncated"] = True
            window = [as_object(row) for row in rows]
            window = [row for row in window if (optional_int(row.get(COUNT)) or 0) >= by.min_count]
            window = window[opts.offset :]
            ready = True
        elif pub.platform == "ckan":
            if opts.search:
                raise InvalidOptions("On CKAN portals, group_by takes filters and no search")
            resource_id = await self._ckan_table(opts)
            data["resource_id"] = resource_id
            sql = ckan_group_sql(
                resource_id, opts.filters, by, limit=opts.limit + 1, offset=opts.offset
            )
            try:
                with replaceable():
                    response, result = await self._ckan("datastore_search_sql", {"sql": sql})
                window = [as_object(row) for row in require_list(result.get("records"))]
                ready = True
            except UpstreamError as exc:
                if isinstance(exc, UpstreamRateLimited):
                    raise
                # Many CKAN portals turn SQL off.
                every = opts.model_copy(
                    update={
                        "limit": _SCAN_LIMIT,
                        "offset": 0,
                        "order_by": None,
                        "select": [*by.columns, *by.sums],
                        "group_by": None,
                    }
                )
                response, result, scan = await self._scan(resource_id, every)
                data["scan"] = scan
                read = [as_object(row) for row in require_list(result.get("records"))]
                window = merge_groups(read, by)
            urls.append(response.url)
        else:
            raise UpstreamError("No record reader for this publisher")
        if any(COUNT not in row for row in window):
            raise UpstreamError(
                f"{pub.id} sent groups without a count, so this is not evidence that no row fits"
            )
        if not ready:
            data["groups"] = len(window)
            window = sort_rows(window, by.order_by, by.descending)[opts.offset :]
        more = len(window) > opts.limit
        records: list[JsonValue] = []
        for row in window[: opts.limit]:
            # Socrata leaves a blank cell out and sends numbers as text.
            whole: JsonDict = {name: row.get(name) for name in by.columns}
            whole[COUNT] = _whole(row.get(COUNT))
            for name in by.totals:
                whole[name] = _plain_number(row.get(name))
            records.append(whole)
        end = opts.offset + len(records)
        if past := window_note(opts.offset, len(records), None, None, _LAST_ROW):
            notes.append(str(past["note"]))
        data |= {"records": records, "count": len(records), "note": " ".join(notes)}
        return AdapterResult(
            data=data,
            primitives=[
                Entity(
                    id=stable_id(pub.id, [key, list(by.columns), row]),
                    provider=pub.id,
                    name=(label := _group_label(as_object(row), by))[:180],
                    title=label[:180],
                    entity_type="dataset_group",
                    url=urls[0],
                    identifiers={"dataset_id": key},
                    attributes={"columns": row},
                )
                for row in records
            ],
            source_urls=urls,
            page=Page(total=None, next_cursor=str(end) if more else None),
        )

    async def _rows(self, opts: RowQuery) -> AdapterResult:
        pub = self.publisher
        if opts.patterns and pub.platform != "socrata":
            raise InvalidOptions("# in a column name works on Socrata portals only")
        if by := opts.grouping:
            if opts.resource_id and pub.platform != "ckan":
                raise InvalidOptions("resource_id applies to CKAN portals only")
            return await self._groups(opts, by)
        key = opts.dataset_id
        total: int | None = None
        resource_id: str | None = None
        scan: JsonDict | None = None
        urls: list[str] = []
        notes: list[str] = []
        cut = False
        params: dict[str, str | int]
        if opts.resource_id and pub.platform != "ckan":
            raise InvalidOptions("resource_id applies to CKAN portals only")
        if pub.platform == "socrata":
            url = f"{pub.base}/resource/{key}.json"
            matching: dict[str, str | int] = {}
            if opts.filters:
                matching["$where"] = await self._soql_where(opts, notes)
                cut = bool(notes)
            if opts.search:
                matching["$q"] = opts.search
            params = {"$limit": opts.limit, "$offset": opts.offset, **matching}
            if opts.select:
                params["$select"] = soql_select(opts.select)
            if opts.order_by:
                params["$order"] = soql_order(
                    opts.order_by, opts.descending, opts.order_by in numeric_columns(opts.filters)
                )
            response = await self._in_order(url, params, notes)
            payload = response.json()
            if opts.include_total:
                counted = await self._read(url, {"$select": "count(*) as total", **matching})
                total = _total(counted.json())
                urls.append(counted.url)
        elif pub.platform == "opendatasoft":
            if opts.offset + opts.limit > 10_000:
                raise InvalidOptions("This portal pages through 10,000 rows. Add a filter")
            url = f"{pub.base}/api/explore/v2.1/catalog/datasets/{key}/records"
            params = {"limit": opts.limit, "offset": opts.offset}
            if where := odsql_where(opts.filters, opts.search):
                params["where"] = where
            if opts.select:
                params["select"] = odsql_select(opts.select)
            if opts.order_by:
                params["order_by"] = odsql_order(opts.order_by, opts.descending)
            response = await self._read(url, params)
            envelope = as_object(response.json())
            total = optional_int(envelope.get("total_count"))
            payload = envelope.get("results")
        elif pub.platform == "ckan":
            resource_id = await self._ckan_table(opts)
            exact = ckan_exact(opts.filters)
            if exact is None:
                if opts.search:
                    raise InvalidOptions(
                        "On CKAN portals, combine search with eq or in filters only"
                    )
                sql = ckan_sql(
                    resource_id,
                    opts.filters,
                    select=opts.select,
                    order_by=opts.order_by,
                    descending=opts.descending,
                    limit=opts.limit,
                    offset=opts.offset,
                )
                try:
                    with replaceable():
                        response, result = await self._ckan("datastore_search_sql", {"sql": sql})
                except UpstreamError as exc:
                    if isinstance(exc, UpstreamRateLimited):
                        raise
                    # Many CKAN portals turn SQL off. Read the rows and filter them here instead.
                    response, result, scan = await self._scan(resource_id, opts)
                    total = optional_int(result.get("total"))
            else:
                params = {
                    "resource_id": resource_id,
                    "limit": opts.limit,
                    "offset": opts.offset,
                }
                if opts.filters:
                    params["filters"] = exact
                if opts.search:
                    params["q"] = opts.search
                if opts.select:
                    params["fields"] = ",".join(opts.select)
                if opts.order_by:
                    quoted = opts.order_by.replace('"', '""')
                    order = "desc" if opts.descending else "asc"
                    params["sort"] = f'"{quoted}" {order}, {CKAN_ROW_ID} asc'
                response, result = await self._ckan("datastore_search", params)
                total = optional_int(result.get("total"))
            payload = result.get("records")
        else:
            raise UpstreamError("No record reader for this publisher")
        urls.insert(0, response.url)
        rows = require_list(payload)
        if len(rows) > opts.limit:
            raise UpstreamError("Invalid row count")
        if not rows and total and opts.offset < total:
            raise UpstreamError(
                f"The portal counts {total:,} rows and sent none, so this is not evidence that no "
                "row fits"
            )
        items: list[Primitive] = []
        for index, obj in enumerate(rows, start=opts.offset):
            row = as_object(obj)
            # Public tables need not have a unique key, even for duplicate rows.
            label = next(
                (
                    f"{k} = {v}"
                    for k, v in row.items()
                    if isinstance(v, (int, str, float)) and v != ""
                ),
                f"{key} row {index + 1}",
            )
            items.append(
                Entity(
                    id=stable_id(pub.id, [key, index, row]),
                    provider=pub.id,
                    name=label[:180],
                    title=label[:180],
                    entity_type="dataset_row",
                    url=response.url,
                    identifiers={"dataset_id": key, "offset": str(index)},
                    attributes={"columns": row},
                )
            )
        reach = _LAST_HIT if pub.platform == "opendatasoft" else _LAST_ROW
        last = reach - opts.limit if reach == _LAST_HIT else reach
        following = next_offset(opts.offset, len(rows), total, opts.limit, last)
        if past := window_note(opts.offset, len(rows), total, following, reach):
            notes.append(str(past["note"]))
        data: JsonDict = {"dataset_id": key, "records": rows, "count": len(rows)}
        if notes:
            data["note"] = " ".join(notes)
        if cut:
            data["truncated"] = True
        if total is not None:
            data["total"] = total
        if resource_id is not None:
            data["resource_id"] = resource_id
        if scan is not None:
            data["scan"] = scan
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=urls,
            upstream_status=response.status_code,
            page=Page(total=total, next_cursor=following),
        )

    def _request(self, opts: CatalogQuery) -> tuple[str, dict[str, str | int]]:
        platform = self.publisher.platform
        if platform == "ckan":
            return "/api/3/action/package_search", {
                "rows": opts.limit,
                "start": opts.offset,
                "q": opts.query or "",
            }
        if platform == "dataverse":
            return "/api/search", {
                "type": "dataset",
                "per_page": opts.limit,
                "start": opts.offset,
                "q": opts.query or "*",
            }
        params: dict[str, str | int] = {"limit": opts.limit, "offset": opts.offset}
        if platform == "socrata":
            params["only"] = "datasets"
            params["domains"] = self.publisher.host
            if opts.query:
                params["q"] = opts.query
            return "/api/catalog/v1", params
        if opts.query:
            term = opts.query.replace("\\", "\\\\").replace('"', '\\"')
            params["where"] = f'search("{term}")'
        return "/api/explore/v2.1/catalog/datasets", params

    def _dataset(self, row: dict[str, JsonValue]) -> Dataset:
        pub = self.publisher
        links: list[Distribution] = []
        url: str | None
        if pub.platform == "ckan":
            key = _text(row.get("id"))
            name = _text(row.get("title")) or _text(row.get("name"))
            ref = _text(row.get("name")) or key
            url = f"{pub.base}/dataset/{quote(ref or '', safe='')}"
            notes, rights = _text(row.get("notes")), _text(row.get("license_title"))
            for raw in as_list(row.get("resources")) or []:
                file = as_object(raw)
                if href := _link(file.get("url")):
                    links.append(
                        Distribution(
                            url=href,
                            format=_text(file.get("format")),
                            title=_text(file.get("name")),
                        )
                    )
        elif pub.platform == "socrata":
            item = as_object(row.get("resource"))
            key, name = _text(item.get("id")), _text(item.get("name"))
            notes, rights = _text(item.get("description")), _text(item.get("license"))
            url = _link(row.get("permalink"))
            if not url or urlsplit(url).hostname != pub.host:
                raise UpstreamError("Dataset belongs to another portal")
            links.append(Distribution(url=f"{pub.base}/resource/{key}.json", format="JSON"))
        elif pub.platform == "dataverse":
            key, name = _text(row.get("global_id")), _text(row.get("name"))
            notes, rights = _text(row.get("description")), _text(row.get("license"))
            url = _link(row.get("url"))
        else:
            meta = as_object(as_object(row.get("metas")).get("default"))
            key, name = _text(row.get("dataset_id")), _text(meta.get("title"))
            notes, rights = _text(meta.get("description")), _text(meta.get("license"))
            path = quote(key or "", safe="")
            url = f"{pub.base}/explore/dataset/{path}/"
            links.append(
                Distribution(
                    url=f"{pub.base}/api/explore/v2.1/catalog/datasets/{path}/records",
                    format="JSON",
                )
            )
        if not key or not name or not url:
            raise UpstreamError("Missing dataset identifier, title or URL")
        identifiers = {"dataset_id": key}
        if pub.sample and re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", key):
            identifiers["row_dataset"] = key
        return Dataset(
            id=f"{pub.id}:{key}",
            provider=pub.id,
            title=name,
            name=name,
            url=url,
            identifiers=identifiers,
            description=notes,
            publisher=pub.name,
            distributions=links,
            attributes={"license": rights} if rights else {},
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if (
            capability_id == "records.query"
            and self.publisher.sample
            and isinstance(options, RowQuery)
        ):
            return await self._rows(options)
        if (
            capability_id == "datasets.describe"
            and self.publisher.sample
            and isinstance(options, DescribeQuery)
        ):
            return await self._describe(options.dataset_id)
        if capability_id != "datasets.search" or not isinstance(options, CatalogQuery):
            raise UpstreamError("Expected a dataset search")
        pub = self.publisher
        path, params = self._request(options)
        result = await self.http.get(
            pub.base + path,
            params=params,
            allowed_hosts=(pub.host,),
            timeout_seconds=self._timeout_seconds,
        )
        ensure_success(result, provider=pub.id)
        payload = as_object(result.json())
        rows_key, total_key = "results", "total_count"
        if pub.platform == "ckan":
            if payload.get("success") is not True:
                raise UpstreamError("CKAN search failed")
            payload, total_key = as_object(payload.get("result")), "count"
        elif pub.platform == "dataverse":
            if payload.get("status") != "OK":
                raise UpstreamError("Dataverse search failed")
            payload, rows_key = as_object(payload.get("data")), "items"
        elif pub.platform == "socrata":
            total_key = "resultSetSize"
        total = optional_int(payload.get(total_key))
        rows = require_list(payload.get(rows_key))
        if total is None or total < len(rows) or len(rows) > options.limit:
            raise UpstreamError("Invalid catalog count or page size")
        if not rows and options.offset < total:
            raise UpstreamError(
                f"The portal counts {total:,} datasets and sent none, so this is not evidence that "
                "no dataset fits"
            )
        items: list[Primitive] = [self._dataset(as_object(row)) for row in rows]
        if len({item.id for item in items}) != len(items):
            raise UpstreamError("Duplicate dataset IDs in page")
        following = next_offset(
            options.offset, len(items), total, options.limit, _LAST_HIT - options.limit
        )
        return AdapterResult(
            data={
                "datasets": [item.model_dump(mode="json", exclude_none=True) for item in items],
                "count": len(items),
                "total": total,
                "country": pub.country,
                **window_note(options.offset, len(items), total, following, _LAST_HIT),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=items,
            page=Page(total=total, next_cursor=following),
        )
