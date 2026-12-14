"""Fixed-host STAC catalog discovery over the public STAC API."""

from __future__ import annotations

import json
from importlib import resources
from typing import cast
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Dataset, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object


def _sites() -> dict[str, str]:
    path = resources.files("pergamon.data").joinpath("stac_sites.json")
    values = json.loads(path.read_bytes())
    return {str(key): str(value) for key, value in values.items()}


class StacSiteOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    limit: int = Field(default=20, ge=1, le=100)


class StacCollectionOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    collection_id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,200}$")


class StacAdapter(SourceAdapter):
    provider_id = "stac"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._sites = _sites()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"collections.list", "collections.get"}

    def configured_options(self) -> dict[str, list[str]]:
        return {"site": sorted(self._sites)}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="STAC catalogs",
            description="List and inspect collections from fixed public STAC API catalogs.",
            homepage="https://stacspec.org",
            license="Catalog and collection licenses vary",
            attribution="STAC catalog publisher",
            capabilities=(
                CapabilityDescriptor(
                    id="collections.list",
                    summary="List collections in a configured STAC API catalog.",
                    input_model=StacSiteOptions,
                ),
                CapabilityDescriptor(
                    id="collections.get",
                    summary="Get one STAC collection by id.",
                    input_model=StacCollectionOptions,
                ),
            ),
        )

    def _base(self, site: str) -> tuple[str, tuple[str, ...]]:
        base = self._sites.get(site)
        if not base:
            raise InvalidOptions(f"Unknown configured STAC site: {site}")
        host = urlsplit(base).hostname
        if not host:
            raise InvalidOptions(f"Invalid configured STAC URL: {site}")
        return base.rstrip("/"), (host,)

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "collections.list":
            return await self._list(cast(StacSiteOptions, options))
        if capability_id == "collections.get":
            return await self._get(cast(StacCollectionOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    @staticmethod
    def _dataset(site: str, collection: dict[str, JsonValue], url: str) -> Dataset:
        key = collection.get("id")
        if not isinstance(key, str) or not key.strip():
            raise UpstreamError("STAC collection has no id")
        title = collection.get("title")
        name = title.strip() if isinstance(title, str) and title.strip() else key
        description = collection.get("description")
        return Dataset(
            id=f"stac:{site}:{key}",
            provider="stac",
            title=name,
            name=name,
            description=description if isinstance(description, str) else None,
            url=url,
            identifiers={"site": site, "collection": key},
            attributes=dict(collection),
        )

    async def _list(self, options: StacSiteOptions) -> AdapterResult:
        base, hosts = self._base(options.site)
        result = await self._http.get(
            f"{base}/collections",
            allowed_hosts=hosts,
            params={"limit": options.limit},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="STAC collections response")
        collections = as_list(payload.get("collections"), context="STAC collections")
        limited = collections[: options.limit]
        items = []
        for raw in limited:
            collection = as_object(raw, context="STAC collection")
            key = str(collection.get("id") or "")
            items.append(
                self._dataset(
                    options.site,
                    collection,
                    f"{base}/collections/{quote(key, safe='')}",
                )
            )
        return AdapterResult(
            data={
                "site": options.site,
                "collections": limited,
                "count": len(limited),
            },
            source_urls=[result.url],
            primitives=cast(list[Primitive], items),
            attribution="STAC catalog publisher",
        )

    async def _get(self, options: StacCollectionOptions) -> AdapterResult:
        base, hosts = self._base(options.site)
        url = f"{base}/collections/{quote(options.collection_id, safe='')}"
        result = await self._http.get(url, allowed_hosts=hosts)
        if result.status_code == 404:
            raise ResourceNotFound(f"STAC collection not found: {options.collection_id}")
        ensure_success(result, provider=self.provider_id)
        collection = as_object(result.json(), context="STAC collection response")
        item = self._dataset(options.site, collection, url)
        return AdapterResult(
            data={"site": options.site, "collection": collection},
            source_urls=[result.url],
            primitives=cast(list[Primitive], [item]),
            attribution="STAC catalog publisher",
        )
