"""Independent publishers with fixed HTTPS origins and a shared dataset search contract."""

from __future__ import annotations

import re
from functools import lru_cache
from importlib import resources
from typing import Literal
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, Field, JsonValue, TypeAdapter, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import as_list, stable_id, string_value
from pergamon.primitives import Dataset, Distribution, Entity, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list as require_list
from pergamon.providers.utils import as_object, optional_int


class RowQuery(BaseModel, extra="forbid"):
    dataset_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,150}$")
    limit: int = Field(default=5, ge=1, le=25)
    offset: int = Field(default=0, ge=0, le=9975)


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


class PortalAdapter(SourceAdapter):
    def __init__(
        self, http: HttpGateway, publisher: Publisher, *, timeout_seconds: float | None = None
    ) -> None:
        self.http = http
        self.publisher = publisher
        self._timeout_seconds = timeout_seconds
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
                        id="records.query",
                        summary="Read public rows by dataset ID from this catalog.",
                        input_model=RowQuery,
                    ),
                )
                if pub.sample
                else ()
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {cap.id for cap in self.descriptor.capabilities}

    async def _rows(self, opts: RowQuery) -> AdapterResult:
        pub = self.publisher
        key = opts.dataset_id
        total: int | None = None
        resource_id: str | None = None
        if pub.platform == "socrata":
            url = f"{pub.base}/resource/{key}.json"
            params = {"$limit": opts.limit, "$offset": opts.offset}
            response = await self.http.get(url, params=params, allowed_hosts=(pub.host,))
            ensure_success(response, provider=pub.id)
            payload = response.json()
        elif pub.platform == "opendatasoft":
            url = f"{pub.base}/api/explore/v2.1/catalog/datasets/{key}/records"
            params = {"limit": opts.limit, "offset": opts.offset}
            response = await self.http.get(url, params=params, allowed_hosts=(pub.host,))
            ensure_success(response, provider=pub.id)
            payload = response.json()
            envelope = as_object(payload)
            total = optional_int(envelope.get("total_count"))
            payload = envelope.get("results")
        elif pub.platform == "ckan":
            package = await self.http.get(
                f"{pub.base}/api/3/action/package_show",
                params={"id": key},
                allowed_hosts=(pub.host,),
                timeout_seconds=self._timeout_seconds,
            )
            ensure_success(package, provider=pub.id)
            package_payload = as_object(package.json(), context="CKAN package")
            if package_payload.get("success") is not True:
                raise UpstreamError("CKAN package lookup failed")
            package_result = as_object(package_payload.get("result"), context="CKAN package result")
            resources = require_list(package_result.get("resources"), context="CKAN resources")
            resource_id = next(
                (
                    value
                    for raw in resources
                    if isinstance(raw, dict)
                    and raw.get("datastore_active") is True
                    and (value := string_value(raw.get("id")))
                ),
                None,
            )
            if not resource_id:
                raise UpstreamError("Dataset has no datastore resource")
            response = await self.http.get(
                f"{pub.base}/api/3/action/datastore_search",
                params={"resource_id": resource_id, "limit": opts.limit, "offset": opts.offset},
                allowed_hosts=(pub.host,),
                timeout_seconds=self._timeout_seconds,
            )
            ensure_success(response, provider=pub.id)
            payload = response.json()
            envelope = as_object(payload, context="CKAN datastore")
            if envelope.get("success") is not True:
                raise UpstreamError("CKAN datastore query failed")
            result = as_object(envelope.get("result"), context="CKAN datastore result")
            total = optional_int(result.get("total"))
            payload = result.get("records")
        else:
            raise UpstreamError("No record reader for this publisher")
        rows = require_list(payload)
        if len(rows) > opts.limit:
            raise UpstreamError("Invalid row count")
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
        end = opts.offset + len(rows)
        more = len(rows) == opts.limit and (total is None or end < total) and end <= 9975
        data = {"dataset_id": key, "records": rows, "count": len(rows)}
        if resource_id is not None:
            data["resource_id"] = resource_id
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=[response.url],
            upstream_status=response.status_code,
            page=Page(total=total, next_cursor=str(end) if more else None),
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
        items: list[Primitive] = [self._dataset(as_object(row)) for row in rows]
        if len({item.id for item in items}) != len(items):
            raise UpstreamError("Duplicate dataset IDs in page")
        end = options.offset + len(items)
        more = bool(items) and end < total and end + options.limit <= 10000
        return AdapterResult(
            data={
                "datasets": [item.model_dump(mode="json", exclude_none=True) for item in items],
                "count": len(items),
                "total": total,
                "country": pub.country,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=items,
            page=Page(total=total, next_cursor=str(end) if more else None),
        )
