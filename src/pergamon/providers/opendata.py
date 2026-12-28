from __future__ import annotations

import re
from typing import Literal, cast
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, Field, JsonValue

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import (
    HttpGateway,
    HttpResult,
    count_reads,
    ensure_allowed_url,
    ensure_success,
)
from pergamon.providers.base import SourceAdapter
from pergamon.providers.table_query import (
    SOCRATA_ROW_ID,
    SODA3_TIMEOUT_SECONDS,
    next_offset,
    soda3_body,
    window_note,
)
from pergamon.providers.utils import as_list, as_object, identified, optional_int

# The last position that each option takes. No page after it is offered.
_LAST_HIT = 10_000
_LAST_ROW = 1_000_000
_LAST_OCCURRENCE = 100_000
_LAST_PAGE = 1_000
# Names, system names such as :updated_at, * and :*. An expression can be a total, which has no
# row ID to sort by.
_PLAIN_COLUMN = r"\s*(?::?\*|`?:?\w+`?)\s*"
_PLAIN_COLUMNS = re.compile(rf"{_PLAIN_COLUMN}(?:,{_PLAIN_COLUMN})*")


class SocrataQueryOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    dataset_id: str = Field(pattern=r"^[a-z0-9]{4}-[a-z0-9]{4}$")
    select: str | None = Field(default=None, max_length=2_000)
    where: str | None = Field(default=None, max_length=4_000)
    order: str | None = Field(default=None, max_length=500)
    limit: int = Field(default=100, ge=1, le=50_000)
    offset: int = Field(default=0, ge=0, le=1_000_000)


class SocrataCatalogOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    query: str | None = Field(default=None, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class CKANSearchOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    query: str = Field(default="", max_length=500)
    rows: int = Field(default=20, ge=1, le=100)
    start: int = Field(default=0, ge=0, le=10_000)


class CKANPackageOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    id: str = Field(min_length=2, max_length=200)


class CKANDataOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    resource_id: str = Field(min_length=2, max_length=200)
    query: str | None = Field(default=None, max_length=500)
    limit: int = Field(default=100, ge=1, le=5_000)
    offset: int = Field(default=0, ge=0, le=1_000_000)


class OpenFoodFactsProductOptions(BaseModel):
    barcode: str = Field(pattern=r"^\d{8,14}$")


class OpenFoodFactsSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    page: int = Field(default=1, ge=1, le=1_000)
    page_size: int = Field(default=20, ge=1, le=100)


class GBIFSpeciesSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class GBIFKeyOptions(BaseModel):
    key: int = Field(ge=1)


class GBIFOccurrenceOptions(BaseModel):
    taxon_key: int | None = Field(default=None, ge=1)
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    limit: int = Field(default=20, ge=1, le=300)
    offset: int = Field(default=0, ge=0, le=100_000)


class OpenMeteoForecastOptions(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    hourly: list[str] | None = Field(default=None, max_length=30)
    daily: list[str] | None = Field(default=None, max_length=30)
    current: list[str] = Field(default_factory=lambda: ["temperature_2m"], max_length=30)
    temperature_unit: Literal["celsius", "fahrenheit"] | None = None
    forecast_days: int = Field(default=7, ge=1, le=16)
    timezone: str = Field(default="auto", pattern=r"^[A-Za-z0-9_+./-]{1,80}$")


class OpenMeteoGeocodingOptions(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    count: int = Field(default=10, ge=1, le=100)
    language: str = Field(default="en", pattern=r"^[a-z-]{2,12}$")


class OpenTopoDataOptions(BaseModel):
    dataset: str = Field(default="srtm90m", pattern=r"^[a-z0-9]+$", max_length=40)
    locations: list[tuple[float, float]] = Field(min_length=1, max_length=100)


class DataCiteSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    page_size: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=1_000)


class DataCiteGetOptions(BaseModel):
    doi: str = Field(min_length=3, max_length=300)


class ZenodoSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    size: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=1_000)


class ZenodoRecordOptions(BaseModel):
    id: int = Field(ge=1)


class SocrataAdapter(SourceAdapter):
    provider_id = "socrata"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._soda3_datasets: set[tuple[str, str]] = set()
        super().__init__()

    def configured_options(self) -> dict[str, list[str]]:
        return {"site": sorted(self._settings.socrata_sites)}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Socrata open-data portals",
            description="Query configured Socrata datasets with SoQL and catalog search.",
            homepage="https://dev.socrata.com",
            license="Dataset-specific licenses; Socrata API terms apply",
            attribution="Socrata portal publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="records.query",
                    summary="Query a Socrata dataset with SoQL.",
                    input_model=SocrataQueryOptions,
                ),
                CapabilityDescriptor(
                    id="datasets.search",
                    summary="Search public datasets in a configured Socrata portal catalog.",
                    input_model=SocrataCatalogOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "records.query":
            return await self._query(cast(SocrataQueryOptions, options))
        if capability_id == "datasets.search":
            return await self._catalog(cast(SocrataCatalogOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    def publisher_origin(self, site: str) -> str | None:
        base = self._settings.socrata_sites.get(site)
        return base.rstrip("/") if base else None

    def _site(self, site: str) -> tuple[str, tuple[str, ...]]:
        base = self.publisher_origin(site)
        if not base:
            raise InvalidOptions(f"Unknown configured Socrata site: {site}")
        host = urlsplit(base).hostname
        if not host:
            raise InvalidOptions(f"Invalid configured Socrata site URL: {site}")
        ensure_allowed_url(base, (host,))
        return base, (host,)

    async def _query(self, options: SocrataQueryOptions) -> AdapterResult:
        base, hosts = self._site(options.site)
        token = self._settings.socrata_app_token
        params: dict[str, str | int | float | bool | None] = {
            "$limit": options.limit,
            "$offset": options.offset,
        }
        if options.select:
            params["$select"] = options.select
        if options.where:
            params["$where"] = options.where
        if options.order:
            params["$order"] = options.order
        elif not options.select or _PLAIN_COLUMNS.fullmatch(options.select):
            # Pages of a table without an order can repeat one row and skip another.
            params["$order"] = SOCRATA_ROW_ID
        result = await self._rows(base, options.dataset_id, hosts, params, token)
        unnumbered = (
            result.status_code == 400 and not options.order and SOCRATA_ROW_ID in result.text
        )
        if unnumbered and params.pop("$order", None):
            # Some views have no row ID, so their pages have no fixed order.
            result = await self._rows(base, options.dataset_id, hosts, params, token)
        ensure_success(result, provider=self.provider_id)
        records = as_list(result.json(), context="Socrata records")
        next_cursor = next_offset(options.offset, len(records), None, options.limit, _LAST_ROW)
        note = window_note(options.offset, len(records), None, next_cursor, _LAST_ROW)
        if next_cursor and "$order" not in params:
            note = {
                "note": "The order of these rows is not fixed, so pages can repeat a row and leave "
                "another one out. Set order to a column without repeated values before you read "
                "several pages."
            }
        return AdapterResult(
            data={
                "site": options.site,
                "dataset_id": options.dataset_id,
                "records": records,
                "count": len(records),
                **note,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=None),
            attribution=f"Socrata site: {options.site}",
        )

    async def _rows(
        self,
        base: str,
        dataset_id: str,
        hosts: tuple[str, ...],
        params: dict[str, str | int | float | bool | None],
        token: str | None,
    ) -> HttpResult:
        headers = {"X-App-Token": token} if token else None
        dataset_key = (base, dataset_id)
        if token and dataset_key in self._soda3_datasets:
            result = await self._query_soda3(base, dataset_id, hosts, params, token)
        else:
            with count_reads() as tried:
                result = await self._http.get(
                    f"{base}/resource/{dataset_id}.json",
                    allowed_hosts=hosts,
                    params=params,
                    headers=headers,
                )
                # Some Socrata portals (e.g. data.transportation.gov) reject SODA 2 with 403/429
                # even when an app token is supplied; fall back to SODA 3 POST /api/v3/views/...
                refused = result.status_code in {403, 429}
                if refused and token:
                    tried.failed = 0  # The other address gives the same rows and counts for itself.
            if refused and token:
                result = await self._query_soda3(base, dataset_id, hosts, params, token)
                if 200 <= result.status_code < 300:
                    self._soda3_datasets.add(dataset_key)
        return result

    async def _query_soda3(
        self,
        base: str,
        dataset_id: str,
        hosts: tuple[str, ...],
        params: dict[str, str | int | float | bool | None],
        token: str,
    ) -> HttpResult:
        soda3_params: dict[str, str | int] = {
            key: value
            for key, value in params.items()
            if isinstance(value, (str, int)) and not isinstance(value, bool)
        }
        return await self._http.post_json(
            f"{base}/api/v3/views/{dataset_id}/query.json",
            json_body=soda3_body(soda3_params),
            headers={"X-App-Token": token},
            allowed_hosts=hosts,
            timeout_seconds=SODA3_TIMEOUT_SECONDS,
        )

    async def _catalog(self, options: SocrataCatalogOptions) -> AdapterResult:
        base, hosts = self._site(options.site)
        token = self._settings.socrata_app_token
        headers = {"X-App-Token": token} if token else None
        params: dict[str, str | int | float | bool | None] = {
            "limit": options.limit,
            "offset": options.offset,
        }
        if options.query:
            params["q"] = options.query
        result = await self._http.get(
            f"{base}/api/catalog/v1",
            allowed_hosts=hosts,
            params=params,
            headers=headers,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Socrata catalog")
        results = as_list(payload.get("results"), context="Socrata catalog results")
        total = optional_int(payload.get("resultSetSize"))
        next_cursor = next_offset(options.offset, len(results), total, options.limit, _LAST_HIT)
        return AdapterResult(
            data={
                "site": options.site,
                "datasets": results,
                "count": len(results),
                "total": total,
                **window_note(options.offset, len(results), total, next_cursor, _LAST_HIT),
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution=f"Socrata site: {options.site}",
        )


class CKANAdapter(SourceAdapter):
    provider_id = "ckan"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._soda3_datasets: set[tuple[str, str]] = set()
        super().__init__()

    def configured_options(self) -> dict[str, list[str]]:
        return {"site": sorted(self._settings.ckan_sites)}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CKAN open-data portals",
            description="Search configured CKAN catalogs and query DataStore resources.",
            homepage="https://ckan.org",
            license="Dataset-specific licenses; CKAN portal terms apply",
            attribution="CKAN portal publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="packages.search",
                    summary="Search a CKAN package catalog.",
                    input_model=CKANSearchOptions,
                ),
                CapabilityDescriptor(
                    id="packages.get",
                    summary="Get one CKAN package by id or name.",
                    input_model=CKANPackageOptions,
                ),
                CapabilityDescriptor(
                    id="datastore.search",
                    summary="Query a CKAN DataStore resource.",
                    input_model=CKANDataOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "packages.search":
            return await self._search(cast(CKANSearchOptions, options))
        if capability_id == "packages.get":
            return await self._package(cast(CKANPackageOptions, options))
        if capability_id == "datastore.search":
            return await self._datastore(cast(CKANDataOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    def _site(self, site: str) -> tuple[str, tuple[str, ...]]:
        base = self._settings.ckan_sites.get(site)
        if not base:
            raise InvalidOptions(f"Unknown configured CKAN site: {site}")
        base = base.rstrip("/")
        host = urlsplit(base).hostname
        if not host:
            raise InvalidOptions(f"Invalid configured CKAN site URL: {site}")
        ensure_allowed_url(base, (host,))
        return base, (host,)

    async def _action(
        self,
        site: str,
        action: str,
        params: dict[str, str | int | float | bool | None],
    ) -> tuple[dict[str, JsonValue], str]:
        base, hosts = self._site(site)
        result = await self._http.get(
            f"{base}/api/3/action/{action}",
            allowed_hosts=hosts,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context=f"CKAN {action}")
        if payload.get("success") is not True:
            raise UpstreamError(f"CKAN {action} failed: {payload.get('error')}")
        return as_object(payload.get("result"), context=f"CKAN {action} result"), result.url

    async def _search(self, options: CKANSearchOptions) -> AdapterResult:
        result, url = await self._action(
            options.site,
            "package_search",
            {"q": options.query, "rows": options.rows, "start": options.start},
        )
        packages = as_list(result.get("results"), context="CKAN packages")
        total = optional_int(result.get("count"))
        next_cursor = next_offset(options.start, len(packages), total, options.rows, _LAST_HIT)
        return AdapterResult(
            data={
                "site": options.site,
                "packages": packages,
                "count": len(packages),
                "total": total,
                **window_note(options.start, len(packages), total, next_cursor, _LAST_HIT),
            },
            source_urls=[url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution=f"CKAN site: {options.site}",
        )

    async def _package(self, options: CKANPackageOptions) -> AdapterResult:
        result, url = await self._action(options.site, "package_show", {"id": options.id})
        return AdapterResult(
            data={"package": identified(result, "id", "name", context="CKAN package")},
            source_urls=[url],
            attribution=f"CKAN site: {options.site}",
        )

    async def _datastore(self, options: CKANDataOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "resource_id": options.resource_id,
            "limit": options.limit,
            "offset": options.offset,
        }
        if options.query:
            params["q"] = options.query
        result, url = await self._action(options.site, "datastore_search", params)
        records = as_list(result.get("records"), context="CKAN DataStore records")
        total = optional_int(result.get("total"))
        next_cursor = next_offset(options.offset, len(records), total, options.limit, _LAST_ROW)
        return AdapterResult(
            data={
                "site": options.site,
                "resource_id": options.resource_id,
                "records": records,
                "count": len(records),
                "total": total,
                **window_note(options.offset, len(records), total, next_cursor, _LAST_ROW),
            },
            source_urls=[url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution=f"CKAN site: {options.site}",
        )


class OpenFoodFactsAdapter(SourceAdapter):
    provider_id = "openfoodfacts"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Food Facts",
            description="Look up and search the Open Food Facts product database.",
            homepage="https://world.openfoodfacts.org",
            license="Open Database License (ODbL); product images and data have separate rights",
            attribution="Open Food Facts contributors",
            capabilities=(
                CapabilityDescriptor(
                    id="products.get",
                    summary="Get one product by barcode.",
                    input_model=OpenFoodFactsProductOptions,
                ),
                CapabilityDescriptor(
                    id="products.search",
                    summary="Search products by text.",
                    input_model=OpenFoodFactsSearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "products.get":
            return await self._get(cast(OpenFoodFactsProductOptions, options))
        if capability_id == "products.search":
            return await self._search(cast(OpenFoodFactsSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _get(self, options: OpenFoodFactsProductOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://world.openfoodfacts.org/api/v2/product/{options.barcode}.json",
            allowed_hosts=("world.openfoodfacts.org",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Product not found: {options.barcode}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Open Food Facts product")
        if payload.get("status") == 0:
            raise ResourceNotFound(f"Product not found: {options.barcode}")
        product = as_object(payload.get("product"), context="Open Food Facts product")
        return AdapterResult(
            data={"product": product},
            source_urls=[result.url],
            license="ODbL",
            attribution="Open Food Facts contributors",
        )

    async def _search(self, options: OpenFoodFactsSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://world.openfoodfacts.org/cgi/search.pl",
            allowed_hosts=("world.openfoodfacts.org",),
            params={
                "search_terms": options.query,
                "search_simple": 1,
                "action": "process",
                "json": 1,
                "page": options.page,
                "page_size": options.page_size,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Open Food Facts search")
        products = as_list(payload.get("products"), context="Open Food Facts products")
        total = optional_int(payload.get("count"))
        more = bool(products) and total is not None and options.page * options.page_size < total
        next_cursor = str(options.page + 1) if more and options.page < _LAST_PAGE else None
        return AdapterResult(
            data={
                "query": options.query,
                "products": products,
                "count": len(products),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            license="ODbL",
            attribution="Open Food Facts contributors",
        )


class GBIFAdapter(SourceAdapter):
    provider_id = "gbif"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="GBIF",
            description="Search GBIF species and occurrence records.",
            homepage="https://www.gbif.org",
            license="GBIF terms; dataset licenses vary",
            attribution="Global Biodiversity Information Facility",
            capabilities=(
                CapabilityDescriptor(
                    id="species.search",
                    summary="Search GBIF species by name.",
                    input_model=GBIFSpeciesSearchOptions,
                ),
                CapabilityDescriptor(
                    id="species.get",
                    summary="Get one GBIF species by key.",
                    input_model=GBIFKeyOptions,
                ),
                CapabilityDescriptor(
                    id="occurrences.search",
                    summary="Search GBIF occurrence records.",
                    input_model=GBIFOccurrenceOptions,
                ),
                CapabilityDescriptor(
                    id="occurrences.get",
                    summary="Get one GBIF occurrence by key.",
                    input_model=GBIFKeyOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "species.search":
            return await self._species_search(cast(GBIFSpeciesSearchOptions, options))
        if capability_id == "species.get":
            return await self._get("species", cast(GBIFKeyOptions, options))
        if capability_id == "occurrences.search":
            return await self._occurrences(cast(GBIFOccurrenceOptions, options))
        if capability_id == "occurrences.get":
            return await self._get("occurrence", cast(GBIFKeyOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _species_search(self, options: GBIFSpeciesSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.gbif.org/v1/species/search",
            allowed_hosts=("api.gbif.org",),
            params={"q": options.query, "limit": options.limit, "offset": options.offset},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="GBIF species search")
        results = as_list(payload.get("results"), context="GBIF species")
        total = optional_int(payload.get("count"))
        next_cursor = next_offset(options.offset, len(results), total, options.limit, _LAST_HIT)
        return AdapterResult(
            data={
                "results": results,
                "count": len(results),
                "total": total,
                **window_note(options.offset, len(results), total, next_cursor, _LAST_HIT),
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="Global Biodiversity Information Facility",
        )

    async def _get(self, resource: str, options: GBIFKeyOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.gbif.org/v1/{resource}/{options.key}",
            allowed_hosts=("api.gbif.org",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"GBIF {resource} not found: {options.key}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context=f"GBIF {resource}")
        return AdapterResult(
            data={resource: identified(record, "key", context=f"GBIF {resource}")},
            source_urls=[result.url],
            attribution="Global Biodiversity Information Facility",
        )

    async def _occurrences(self, options: GBIFOccurrenceOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "limit": options.limit,
            "offset": options.offset,
        }
        if options.taxon_key:
            params["taxon_key"] = options.taxon_key
        if options.country:
            params["country"] = options.country.upper()
        result = await self._http.get(
            "https://api.gbif.org/v1/occurrence/search",
            allowed_hosts=("api.gbif.org",),
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="GBIF occurrences")
        results = as_list(payload.get("results"), context="GBIF occurrence results")
        total = optional_int(payload.get("count"))
        end_of_records = payload.get("endOfRecords")
        end = options.offset + len(results)
        more = end_of_records is False and bool(results)
        next_cursor = str(end) if more and end <= _LAST_OCCURRENCE else None
        return AdapterResult(
            data={
                "results": results,
                "count": len(results),
                "total": total,
                **window_note(options.offset, len(results), total, next_cursor, _LAST_OCCURRENCE),
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="Global Biodiversity Information Facility",
        )


class OpenMeteoAdapter(SourceAdapter):
    provider_id = "openmeteo"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open-Meteo",
            description="Get open weather forecasts and geocoding from Open-Meteo.",
            homepage="https://open-meteo.com",
            license="Open-Meteo terms; underlying weather data licenses vary",
            attribution="Open-Meteo",
            capabilities=(
                CapabilityDescriptor(
                    id="forecast.get",
                    summary="Get a weather forecast for coordinates.",
                    input_model=OpenMeteoForecastOptions,
                ),
                CapabilityDescriptor(
                    id="geocoding.search",
                    summary="Search Open-Meteo geocoding places.",
                    input_model=OpenMeteoGeocodingOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "forecast.get":
            return await self._forecast(cast(OpenMeteoForecastOptions, options))
        if capability_id == "geocoding.search":
            return await self._geocoding(cast(OpenMeteoGeocodingOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _forecast(self, options: OpenMeteoForecastOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "latitude": options.latitude,
            "longitude": options.longitude,
            "forecast_days": options.forecast_days,
            "timezone": options.timezone,
        }
        if options.temperature_unit:
            params["temperature_unit"] = options.temperature_unit
        if options.hourly:
            params["hourly"] = ",".join(options.hourly)
        if options.daily:
            params["daily"] = ",".join(options.daily)
        if options.current:
            params["current"] = ",".join(options.current)
        result = await self._http.get(
            "https://api.open-meteo.com/v1/forecast",
            allowed_hosts=("api.open-meteo.com",),
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        forecast = as_object(result.json(), context="Open-Meteo forecast")
        for group in ("hourly", "daily", "current"):
            if group in params:
                as_object(forecast.get(group), context=f"Open-Meteo {group} values")
        return AdapterResult(
            data={"forecast": forecast},
            source_urls=[result.url],
            attribution="Open-Meteo",
        )

    async def _geocoding(self, options: OpenMeteoGeocodingOptions) -> AdapterResult:
        result = await self._http.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            allowed_hosts=("geocoding-api.open-meteo.com",),
            params={
                "name": options.name,
                "count": options.count,
                "language": options.language,
                "format": "json",
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Open-Meteo geocoding")
        # This endpoint omits the results field on a successful search with zero hits.
        if set(payload) == {"generationtime_ms"} and type(payload["generationtime_ms"]) in (
            float, int
        ):
            results: list[JsonValue] = []
        else:
            results = as_list(payload.get("results"), context="Open-Meteo places")
        return AdapterResult(
            data={"places": results, "count": len(results)},
            source_urls=[result.url],
            attribution="Open-Meteo",
        )


class OpenTopoDataAdapter(SourceAdapter):
    provider_id = "opentopodata"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Topo Data",
            description="Look up terrain elevation for coordinates across open DEM datasets.",
            homepage="https://www.opentopodata.org",
            license="Open Topo Data terms; DEM dataset licenses vary",
            attribution="Open Topo Data",
            capabilities=(
                CapabilityDescriptor(
                    id="elevation.get",
                    summary="Get elevations for one or more coordinates.",
                    input_model=OpenTopoDataOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "elevation.get":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        elevation = cast(OpenTopoDataOptions, options)
        locations = "|".join(f"{lat},{lon}" for lat, lon in elevation.locations)
        result = await self._http.get(
            f"https://api.opentopodata.org/v1/{elevation.dataset}",
            allowed_hosts=("api.opentopodata.org",),
            params={"locations": locations},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Open Topo Data response")
        as_list(body.get("results"), context="Open Topo Data results")
        return AdapterResult(
            data={"elevation": body},
            source_urls=[result.url],
            attribution="Open Topo Data",
        )


class DataCiteAdapter(SourceAdapter):
    provider_id = "datacite"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="DataCite",
            description="Search the DataCite DOI registry and retrieve DOI metadata.",
            homepage="https://datacite.org",
            license="DataCite terms; DOI metadata is generally factual",
            attribution="DataCite",
            capabilities=(
                CapabilityDescriptor(
                    id="dois.search",
                    summary="Search DataCite DOIs.",
                    input_model=DataCiteSearchOptions,
                ),
                CapabilityDescriptor(
                    id="dois.get",
                    summary="Get one DataCite DOI record.",
                    input_model=DataCiteGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "dois.search":
            return await self._search(cast(DataCiteSearchOptions, options))
        if capability_id == "dois.get":
            return await self._get(cast(DataCiteGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: DataCiteSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.datacite.org/dois",
            allowed_hosts=("api.datacite.org",),
            params={
                "query": options.query,
                "page[size]": options.page_size,
                "page[number]": options.page,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="DataCite response")
        records = as_list(payload.get("data"), context="DataCite records")
        meta = as_object(payload.get("meta"), context="DataCite metadata")
        total = optional_int(meta.get("total"))
        total_pages = optional_int(meta.get("totalPages"))
        next_cursor = None
        if total_pages is not None and options.page < min(total_pages, _LAST_PAGE):
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={"records": records, "count": len(records), "total": total},
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="DataCite",
        )

    async def _get(self, options: DataCiteGetOptions) -> AdapterResult:
        doi = options.doi.removeprefix("https://doi.org/").removeprefix("http://doi.org/")
        result = await self._http.get(
            f"https://api.datacite.org/dois/{quote(doi, safe='')}",
            allowed_hosts=("api.datacite.org",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"DataCite DOI not found: {doi}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="DataCite DOI")
        return AdapterResult(
            data={"record": as_object(payload.get("data"), context="DataCite DOI record")},
            source_urls=[result.url],
            attribution="DataCite",
        )


class ZenodoAdapter(SourceAdapter):
    provider_id = "zenodo"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Zenodo",
            description="Search Zenodo research records and retrieve metadata and file links.",
            homepage="https://zenodo.org",
            license="Record-specific licenses; Zenodo terms apply",
            attribution="Zenodo / CERN",
            capabilities=(
                CapabilityDescriptor(
                    id="records.search",
                    summary="Search Zenodo records.",
                    input_model=ZenodoSearchOptions,
                ),
                CapabilityDescriptor(
                    id="records.get",
                    summary="Get one Zenodo record by id.",
                    input_model=ZenodoRecordOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "records.search":
            return await self._search(cast(ZenodoSearchOptions, options))
        if capability_id == "records.get":
            return await self._get(cast(ZenodoRecordOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: ZenodoSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://zenodo.org/api/records",
            allowed_hosts=("zenodo.org",),
            params={"q": options.query, "size": options.size, "page": options.page},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Zenodo search")
        hits = as_object(payload.get("hits"), context="Zenodo hits")
        records = as_list(hits.get("hits"), context="Zenodo records")
        total_raw = hits.get("total")
        total = optional_int(total_raw)
        if total is None and isinstance(total_raw, dict):
            total = optional_int(total_raw.get("value"))
        more = bool(records) and total is not None and options.page * options.size < total
        next_cursor = str(options.page + 1) if more and options.page < _LAST_PAGE else None
        return AdapterResult(
            data={"records": records, "count": len(records), "total": total},
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="Zenodo / CERN",
        )

    async def _get(self, options: ZenodoRecordOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://zenodo.org/api/records/{options.id}",
            allowed_hosts=("zenodo.org",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Zenodo record not found: {options.id}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="Zenodo record")
        return AdapterResult(
            data={"record": identified(record, "id", context="Zenodo record")},
            source_urls=[result.url],
            attribution="Zenodo / CERN",
        )
