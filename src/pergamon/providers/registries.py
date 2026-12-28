from __future__ import annotations

from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue

from pergamon.config import WORLDBANK_TIMEOUT_SECONDS
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import as_dict, string_value
from pergamon.providers.base import SourceAdapter
from pergamon.providers.gleif_parents import GLEIFParents, GLEIFParentsOptions
from pergamon.providers.utils import as_list, as_object, optional_int


def _worldbank_rows(
    payload: list[JsonValue], page: int, context: str
) -> tuple[dict[str, JsonValue], list[JsonValue]]:
    """The metadata and rows. The World Bank sends null for the rows when it counts none."""
    metadata = as_object(payload[0], context="World Bank metadata")
    if payload[1] is not None:
        return metadata, as_list(payload[1], context=context)
    total, pages = optional_int(metadata.get("total")), optional_int(metadata.get("pages"))
    if total == 0 or (pages is not None and page > pages):
        return metadata, []
    raise UpstreamError(
        f"The World Bank sent no {context} and did not count zero, so this is not evidence that "
        "none exist"
    )


class WorldBankSeriesOptions(BaseModel):
    country: str = Field(default="US", pattern=r"^[A-Za-z]{2,3}$")
    indicator: str = Field(min_length=2, max_length=80, pattern=r"^[A-Za-z0-9._-]+$")
    year: int | None = Field(default=None, ge=1000, le=9999)
    per_page: int = Field(default=100, ge=1, le=1_000)
    page: int = Field(default=1, ge=1, le=1_000)


class WorldBankListOptions(BaseModel):
    per_page: int = Field(default=100, ge=1, le=1_000)
    page: int = Field(default=1, ge=1, le=1_000)


class WorldBankAdapter(SourceAdapter):
    provider_id = "worldbank"

    def __init__(
        self, http: HttpGateway, *, timeout_seconds: float = WORLDBANK_TIMEOUT_SECONDS
    ) -> None:
        self._timeout = timeout_seconds
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="World Bank Data",
            description="Retrieve World Bank development indicators, countries, and series.",
            homepage="https://data.worldbank.org",
            license="CC BY 4.0 for World Development Indicators unless noted",
            attribution="The World Bank",
            capabilities=(
                CapabilityDescriptor(
                    id="indicators.series",
                    summary=(
                        "Get a country indicator time series by year, such as GDP growth "
                        "or population."
                    ),
                    input_model=WorldBankSeriesOptions,
                ),
                CapabilityDescriptor(
                    id="countries.list",
                    summary="List countries and regions.",
                    input_model=WorldBankListOptions,
                ),
                CapabilityDescriptor(
                    id="indicators.list",
                    summary="List World Bank indicators.",
                    input_model=WorldBankListOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "indicators.series":
            return await self._series(cast(WorldBankSeriesOptions, options))
        if capability_id == "countries.list":
            list_options = cast(WorldBankListOptions, options)
            return await self._list("country", list_options)
        if capability_id == "indicators.list":
            list_options = cast(WorldBankListOptions, options)
            return await self._list("indicator", list_options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _series(self, options: WorldBankSeriesOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.worldbank.org/v2/country/"
            f"{options.country.upper()}/indicator/{options.indicator}",
            allowed_hosts=("api.worldbank.org",),
            params={
                **({"date": str(options.year)} if options.year is not None else {}),
                "format": "json",
                "per_page": options.per_page,
                "page": options.page,
            },
            timeout_seconds=self._timeout,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_list(result.json(), context="World Bank series response")
        if len(payload) < 2:
            raise UpstreamError("World Bank returned an incomplete series response")
        metadata, observations = _worldbank_rows(payload, options.page, "observations")
        total = optional_int(metadata.get("total"))
        pages = optional_int(metadata.get("pages"))
        next_cursor = None
        if pages is not None and options.page < pages:
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={
                "country": options.country.upper(),
                "indicator": options.indicator,
                "metadata": metadata,
                "observations": observations,
                "count": len(observations),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="The World Bank",
        )

    async def _list(self, resource: str, options: WorldBankListOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.worldbank.org/v2/{resource}",
            allowed_hosts=("api.worldbank.org",),
            params={
                "format": "json",
                "per_page": options.per_page,
                "page": options.page,
            },
            timeout_seconds=self._timeout,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_list(result.json(), context=f"World Bank {resource} response")
        if len(payload) < 2:
            raise UpstreamError("World Bank returned an incomplete list response")
        metadata, items = _worldbank_rows(payload, options.page, f"{resource} rows")
        total = optional_int(metadata.get("total"))
        pages = optional_int(metadata.get("pages"))
        next_cursor = None
        if pages is not None and options.page < pages:
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={resource: items, "count": len(items), "total": total},
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="The World Bank",
        )


class GLEIFSearchOptions(BaseModel):
    field: Literal["fulltext", "entity.legalName"] = "fulltext"
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=1_000)


class GLEIFGetOptions(BaseModel):
    lei: str = Field(pattern=r"^[A-Za-z0-9]{20}$")


def _golden_copy_date(payload: dict[str, JsonValue]) -> str | None:
    """When GLEIF published the file that this answer comes from."""
    copy = as_dict((as_dict(payload.get("meta")) or {}).get("goldenCopy")) or {}
    return string_value(copy.get("publishDate"))


class GLEIFAdapter(SourceAdapter):
    provider_id = "gleif"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._parents = GLEIFParents(http)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"lei-records.parents"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="GLEIF Legal Entities",
            description="Search and retrieve Global Legal Entity Identifier records.",
            homepage="https://www.gleif.org",
            license="GLEIF terms; LEI data is public",
            attribution="Global Legal Entity Identifier Foundation",
            capabilities=(
                CapabilityDescriptor(
                    id="lei-records.search",
                    summary=(
                        "Find a legal entity identifier (LEI) by registered name or full text."
                    ),
                    input_model=GLEIFSearchOptions,
                ),
                CapabilityDescriptor(
                    id="lei-records.get",
                    summary="Get one LEI record by 20-character LEI.",
                    input_model=GLEIFGetOptions,
                ),
                CapabilityDescriptor(
                    id="lei-records.parents",
                    summary=(
                        "Get the direct and ultimate accounting-consolidation parent of one LEI, "
                        "each as a parent LEI or a reporting exception, and the head office of a "
                        "branch. Not beneficial ownership; a role with neither is unknown."
                    ),
                    input_model=GLEIFParentsOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "lei-records.search":
            return await self._search(cast(GLEIFSearchOptions, options))
        if capability_id == "lei-records.get":
            return await self._get(cast(GLEIFGetOptions, options))
        if capability_id == "lei-records.parents":
            return await self._parents.execute(cast(GLEIFParentsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: GLEIFSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.gleif.org/api/v1/lei-records",
            allowed_hosts=("api.gleif.org",),
            params={
                f"filter[{options.field}]": options.query,
                "page[size]": options.limit,
                "page[number]": options.page,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="GLEIF response")
        records = as_list(payload.get("data"), context="GLEIF records")
        meta = as_object(payload.get("meta"), context="GLEIF metadata")
        pagination = as_object(meta.get("pagination"), context="GLEIF pagination")
        total = optional_int(pagination.get("total"))
        current_page = optional_int(pagination.get("currentPage"))
        last_page = optional_int(pagination.get("lastPage"))
        next_cursor = None
        if current_page is not None and last_page is not None and current_page < last_page:
            next_cursor = str(current_page + 1)
        return AdapterResult(
            data={
                "records": records,
                "count": len(records),
                "total": total,
                "golden_copy_published_at": _golden_copy_date(payload),
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="Global Legal Entity Identifier Foundation",
        )

    async def _get(self, options: GLEIFGetOptions) -> AdapterResult:
        lei = options.lei.upper()
        result = await self._http.get(
            f"https://api.gleif.org/api/v1/lei-records/{lei}",
            allowed_hosts=("api.gleif.org",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"GLEIF LEI record not found: {lei}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="GLEIF record")
        return AdapterResult(
            data={
                "record": as_object(payload.get("data"), context="GLEIF record data"),
                "golden_copy_published_at": _golden_copy_date(payload),
            },
            source_urls=[result.url],
            attribution="Global Legal Entity Identifier Foundation",
        )
