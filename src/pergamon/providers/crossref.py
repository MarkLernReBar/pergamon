from __future__ import annotations

from typing import cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int

CROSSREF_HOSTS = ("api.crossref.org",)


class WorksSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)
    filter: str | None = Field(default=None, max_length=1_000)
    sort: str | None = Field(default=None, max_length=80)
    order: str | None = Field(default=None, pattern=r"^(asc|desc)$")


class WorkOptions(BaseModel):
    doi: str = Field(min_length=3, max_length=300)


class JournalOptions(BaseModel):
    issn: str = Field(pattern=r"^\d{4}-?\d{3}[\dXx]$")


class CrossrefAdapter(SourceAdapter):
    provider_id = "crossref"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Crossref",
            description="Search scholarly works, retrieve DOI metadata, and look up journals.",
            homepage="https://www.crossref.org",
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
            capabilities=(
                CapabilityDescriptor(
                    id="works.search",
                    summary="Search Crossref works by free text with offset pagination.",
                    input_model=WorksSearchOptions,
                ),
                CapabilityDescriptor(
                    id="works.get",
                    summary="Retrieve one Crossref work by DOI.",
                    input_model=WorkOptions,
                ),
                CapabilityDescriptor(
                    id="journals.get",
                    summary="Retrieve journal metadata and DOI counts by ISSN.",
                    input_model=JournalOptions,
                ),
            ),
        )

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "works.search":
            return await self._search_works(cast(WorksSearchOptions, options))
        if capability_id == "works.get":
            return await self._get_work(cast(WorkOptions, options))
        if capability_id == "journals.get":
            return await self._get_journal(cast(JournalOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search_works(self, options: WorksSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "query": options.query,
            "rows": options.limit,
            "offset": options.offset,
        }
        if options.filter:
            params["filter"] = options.filter
        if options.sort:
            params["sort"] = options.sort
        if options.order:
            params["order"] = options.order
        result = await self._http.get(
            "https://api.crossref.org/works",
            allowed_hosts=CROSSREF_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref works response")
        message = as_object(payload.get("message"), context="Crossref message")
        items = as_list(message.get("items"), context="Crossref items")
        total = optional_int(message.get("total-results"))
        next_cursor = None
        if total is not None and options.offset + len(items) < total:
            next_cursor = str(options.offset + options.limit)
        data: dict[str, JsonValue] = {
            "query": options.query,
            "items": items,
            "count": len(items),
            "total": total,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )

    async def _get_work(self, options: WorkOptions) -> AdapterResult:
        doi = options.doi.removeprefix("https://doi.org/").removeprefix("http://doi.org/")
        result = await self._http.get(
            f"https://api.crossref.org/works/{quote(doi, safe='')}",
            allowed_hosts=CROSSREF_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Crossref work not found: {doi}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref work response")
        message = as_object(payload.get("message"), context="Crossref work")
        return AdapterResult(
            data={"work": message},
            source_urls=[result.url],
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )

    async def _get_journal(self, options: JournalOptions) -> AdapterResult:
        issn = options.issn.replace("-", "")
        result = await self._http.get(
            f"https://api.crossref.org/journals/{issn}",
            allowed_hosts=CROSSREF_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Crossref journal not found: {options.issn}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref journal response")
        message = as_object(payload.get("message"), context="Crossref journal")
        return AdapterResult(
            data={"journal": message},
            source_urls=[result.url],
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )
