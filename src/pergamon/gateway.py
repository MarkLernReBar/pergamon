from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime

from pydantic import JsonValue, ValidationError

from pergamon.cache import CacheStore
from pergamon.config import Settings
from pergamon.contracts import (
    AdapterResult,
    BatchExecuteRequest,
    BatchExecuteResponse,
    BatchItem,
    ErrorDetail,
    ExecuteRequest,
    ExecuteResponse,
    ProviderExecuteRequest,
    SourceProvenance,
)
from pergamon.errors import (
    InvalidOptions,
    NetworkRefused,
    PergamonError,
    UpstreamError,
    UpstreamRateLimited,
)
from pergamon.http import HttpGateway
from pergamon.primitive_mappers import build_primitive_mappers
from pergamon.primitive_utils import PrimitiveMapperRegistry
from pergamon.registry import ProviderRegistry
from pergamon.sales_facts import other_routes
from pergamon.singleflight import SingleFlight


class Gateway:
    def __init__(
        self,
        *,
        settings: Settings,
        registry: ProviderRegistry,
        http: HttpGateway,
        cache: CacheStore,
        primitive_mappers: PrimitiveMapperRegistry | None = None,
    ) -> None:
        self._settings = settings
        self._registry = registry
        self._http = http
        self._cache = cache
        self._primitive_mappers = primitive_mappers or build_primitive_mappers()
        self._singleflight = SingleFlight()

    async def execute(self, request: ExecuteRequest, *, request_id: str) -> ExecuteResponse:
        try:
            adapter, options = self._registry.validate(request)
        except ValidationError as exc:
            raise InvalidOptions(
                "Invalid capability options",
                details={
                    "errors": [
                        {
                            "location": list(error["loc"]),
                            "message": error["msg"],
                            "type": error["type"],
                        }
                        for error in exc.errors(include_url=False)
                    ]
                },
            ) from exc

        ttl = self._resolve_ttl(request.cache_ttl_seconds)
        cache_key = self._cache_key(request.provider, request.capability, request.options)
        if adapter.cacheable and ttl > 0:
            cached = await self._cache.get(cache_key)
            if cached is not None:
                response = ExecuteResponse.model_validate(cached)
                age = (datetime.now(UTC) - response.provenance.fetched_at).total_seconds()
                # Other callers may have populated this key with a longer lifetime.
                if request.cache_ttl_seconds is None or 0 <= age < ttl:
                    response.provenance.cache_hit = True
                    return response

        try:
            result: AdapterResult = await adapter.execute(
                request.capability,
                options,
                request_id=request_id,
            )
        except UpstreamError as exc:
            self._name_other_sources(exc, request)
            raise
        primitives = result.primitives
        # An adapter-owned empty page is authoritative, even if its envelope has metadata.
        if not primitives and request.capability not in adapter.primitive_capabilities():
            primitives = self._primitive_mappers.map(
                request.provider,
                request.capability,
                result.data,
                request.options,
            )
        response = ExecuteResponse(
            provider=request.provider,
            capability=request.capability,
            data=result.data,
            primitives=primitives,
            page=result.page,
            provenance=SourceProvenance(
                source_urls=list(dict.fromkeys(result.source_urls)),
                fetched_at=datetime.now(UTC),
                upstream_status=result.upstream_status,
                license=result.license or adapter.descriptor.license,
                attribution=result.attribution or adapter.descriptor.attribution,
            ),
        )

        result_ttl = self._resolve_ttl(
            request.cache_ttl_seconds
            if request.cache_ttl_seconds is not None
            else result.cache_ttl_seconds
        )
        if adapter.cacheable and result_ttl > 0:
            await self._cache.set(
                cache_key,
                response.model_dump(mode="json"),
                result_ttl,
            )
        return response

    @staticmethod
    def _name_other_sources(error: UpstreamError, request: ExecuteRequest) -> None:
        """A closed door is no answer. Name the publishers that hold the same company fact."""
        shut = isinstance(error, NetworkRefused | UpstreamRateLimited)
        if not shut and error.upstream_status not in (401, 403):
            return
        others = other_routes(f"{request.provider}:{request.capability}")
        if others and (error.details is None or isinstance(error.details, dict)):
            error.details = {**(error.details or {}), "other_sources": list[JsonValue](others)}

    async def execute_coalesced(
        self, request: ExecuteRequest, *, request_id: str
    ) -> ExecuteResponse:
        """Execute with per-key singleflight so concurrent cache misses share one call."""
        ttl = self._resolve_ttl(request.cache_ttl_seconds)
        if ttl <= 0:
            return await self.execute(request, request_id=request_id)
        cache_key = self._cache_key(request.provider, request.capability, request.options)

        async def run() -> ExecuteResponse:
            return await self.execute(request, request_id=request_id)

        return await self._singleflight.run(cache_key, run)

    async def execute_batch(
        self, request: BatchExecuteRequest, *, request_id: str
    ) -> BatchExecuteResponse:
        semaphore = asyncio.Semaphore(5)

        async def run_one(index: int, call: ExecuteRequest) -> BatchItem:
            async with semaphore:
                try:
                    response = await self.execute_coalesced(
                        call,
                        request_id=f"{request_id}:{index}",
                    )
                    return BatchItem(index=index, success=True, response=response)
                except PergamonError as exc:
                    return BatchItem(
                        index=index,
                        success=False,
                        error=ErrorDetail.from_exception(exc),
                    )

        items = await asyncio.gather(
            *(run_one(index, call) for index, call in enumerate(request.calls))
        )
        return BatchExecuteResponse(items=list(items))

    async def execute_provider(
        self,
        provider_id: str,
        request: ProviderExecuteRequest,
        *,
        request_id: str,
    ) -> ExecuteResponse:
        return await self.execute_coalesced(
            ExecuteRequest(
                provider=provider_id,
                capability=request.capability,
                options=request.options,
                cache_ttl_seconds=request.cache_ttl_seconds,
            ),
            request_id=request_id,
        )

    def _resolve_ttl(self, requested: int | None) -> int:
        if requested is None:
            return min(
                self._settings.default_cache_ttl_seconds,
                self._settings.max_cache_ttl_seconds,
            )
        return min(requested, self._settings.max_cache_ttl_seconds)

    @staticmethod
    def _cache_key(provider: str, capability: str, options: object) -> str:
        payload = json.dumps(
            {
                "version": 5
                if provider
                in {
                    "crossref",
                    "artic",
                    "clevelandart",
                    "openlibrary",
                    "internetarchive",
                    "loc",
                    "hal",
                    "fdic-banks",
                    "openmeteo",
                    "zippopotam",
                    "hackernews",
                    "openbeautyfacts",
                    "github",
                    "pypi",
                    "dictionaryapi",
                    "pokeapi",
                    "gutendex",
                    "worldbank",
                    "usgs-water",
                    "gleif",
                    "arxiv",
                    "treasury-fiscaldata",
                    "frankfurter",
                    "wikidata",
                    "rubygems",
                    "packagist",
                    "crates",
                    "npmjs",
                    "datacite",
                    "epo-patents",
                }
                else 4,
                "provider": provider,
                "capability": capability,
                "options": options,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(payload.encode()).hexdigest()
