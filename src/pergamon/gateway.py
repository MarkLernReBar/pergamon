from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime
from weakref import WeakValueDictionary

from pydantic import BaseModel, JsonValue, ValidationError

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
    CacheUnavailable,
    DeadlineExceeded,
    InvalidOptions,
    NetworkRefused,
    PergamonError,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
)
from pergamon.http import HttpGateway, count_reads
from pergamon.primitive_mappers import build_primitive_mappers
from pergamon.primitive_utils import PrimitiveMapperRegistry
from pergamon.providers.base import SourceAdapter
from pergamon.registry import ProviderRegistry
from pergamon.sales_facts import other_routes
from pergamon.singleflight import SingleFlight

logger = logging.getLogger("pergamon")

# Kept beside a cached answer. Readers of the answer itself ignore them.
_STORED_AT = "cache_stored_at"
_LIFETIME = "cache_lifetime_seconds"


class _Turns:
    """The reads of one key that are under way. A slow one must not undo a newer one."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.started = 0
        # The latest start among the reads that already changed what is kept.
        self.settled = 0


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
        # When each source was last read by this process.
        self._last_read: dict[str, datetime] = {}
        self._turns: WeakValueDictionary[str, _Turns] = WeakValueDictionary()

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
            cached = self._cached(await self._cache.get(cache_key), request.cache_ttl_seconds, ttl)
            if cached is not None:
                return cached

        # Held here while this read runs, so an idle key leaves nothing behind.
        turns = self._turns.setdefault(cache_key, _Turns())
        turns.started += 1
        turn = turns.started
        try:
            with count_reads() as reads:
                response, suggested = await self._read(adapter, request, options, request_id)
        except ResourceNotFound:
            if adapter.cacheable and not reads.failed:
                await self._settle(cache_key, turns, turn)
            raise
        except UpstreamError as exc:
            self._name_other_sources(exc, request)
            raise
        except PergamonError:
            raise
        except TimeoutError as exc:
            raise DeadlineExceeded("The time for this source ran out before it answered") from exc
        except Exception as exc:
            # A reply in a shape that the source never sent before, or a fault of ours. Either way
            # the options were fine and nothing is known about the record.
            logger.exception(
                "Failed call %s %s/%s", request_id, request.provider, request.capability
            )
            raise PergamonError(
                "Unexpected source failure. The answer could not be read, so this says nothing "
                "about the record.",
                details={"provider": request.provider, "capability": request.capability},
            ) from exc

        result_ttl = self._resolve_ttl(
            request.cache_ttl_seconds if request.cache_ttl_seconds is not None else suggested
        )
        # Kept, an answer with a hole would hide the source after it is back.
        whole = suggested != 0 and not response.partial
        if adapter.cacheable and whole:
            entry: dict[str, JsonValue] = {
                **response.model_dump(mode="json"),
                _STORED_AT: datetime.now(UTC).isoformat(),
                _LIFETIME: self._resolve_ttl(suggested),
            }
            await self._settle(cache_key, turns, turn, entry, result_ttl)
        return response

    async def _settle(
        self,
        key: str,
        turns: _Turns,
        turn: int,
        entry: dict[str, JsonValue] | None = None,
        ttl: int = 0,
    ) -> None:
        """Keep the answer of a whole read, or drop the older one if it is not to be kept.

        It does neither when a read that began later has already done so.
        """
        async with turns.lock:
            if turn < turns.settled:
                return
            turns.settled = turn
            if entry is not None and ttl > 0:
                await self._cache.set(key, entry, ttl)
            else:
                await self._forget(key)

    async def _forget(self, key: str) -> None:
        """Drop a kept answer once a newer read was whole. The older one must not come back."""
        try:
            if await self._cache.get(key) is not None:
                await self._cache.set(key, None, 1)
        except CacheUnavailable:
            logger.warning("An older answer could not be dropped from the cache")

    async def _read(
        self, adapter: SourceAdapter, request: ExecuteRequest, options: BaseModel, request_id: str
    ) -> tuple[ExecuteResponse, int | None]:
        """Ask the source, and say when its data was read and whether a read failed on the way."""
        with count_reads() as reads:
            try:
                result: AdapterResult = await adapter.execute(
                    request.capability, options, request_id=request_id
                )
            finally:
                if reads.answered:
                    self._last_read[request.provider] = datetime.now(UTC)
        primitives = result.primitives
        # An adapter-owned empty page is authoritative, even if its envelope has metadata.
        if not primitives and request.capability not in adapter.primitive_capabilities():
            primitives = self._primitive_mappers.map(
                request.provider,
                request.capability,
                result.data,
                request.options,
            )
        held = reads.held_since
        fetched_at = datetime.now(UTC)
        if not reads.replied:
            # No publisher was read now, so held data keeps its time. An adapter that asked nobody
            # and does not say that it holds data read it no later than the last read of its
            # source. Without any read, the list is our own.
            last = None if reads.asked else self._last_read.get(request.provider)
            fetched_at = held or last or fetched_at
        response = ExecuteResponse(
            provider=request.provider,
            capability=request.capability,
            data=result.data,
            primitives=primitives,
            page=result.page,
            partial=result.partial or reads.failed > 0,
            provenance=SourceProvenance(
                source_urls=list(dict.fromkeys(result.source_urls)),
                fetched_at=fetched_at,
                upstream_status=result.upstream_status,
                license=result.license or adapter.descriptor.license,
                attribution=result.attribution or adapter.descriptor.attribution,
                oldest_read_at=held,
                failed_reads=max(reads.failed, int(result.partial)),
                retry_helps=result.retry_helps or reads.failed > 0,
            ),
        )
        return response, result.cache_ttl_seconds

    @staticmethod
    def _cached(entry: JsonValue | None, requested: int | None, ttl: int) -> ExecuteResponse | None:
        """A kept answer that is still fresh for this caller. It keeps the time of its real read."""
        if entry is None:
            return None
        try:
            response = ExecuteResponse.model_validate(entry)
            facts = entry if isinstance(entry, dict) else {}
            stored = facts.get(_STORED_AT)
            stored_at = (
                datetime.fromisoformat(stored)
                if isinstance(stored, str)
                else response.provenance.fetched_at
            )
        except ValueError:
            # Another version of Pergamon wrote it. Read the source again and replace it.
            return None
        age = (datetime.now(UTC) - stored_at).total_seconds()
        if requested is not None and not 0 <= age < ttl:
            return None
        # Another caller may have kept it for longer than the source itself suggests.
        lifetime = facts.get(_LIFETIME)
        if requested is None and isinstance(lifetime, int) and age >= lifetime:
            return None
        response.provenance.cache_hit = True
        return response

    @staticmethod
    def _name_other_sources(error: UpstreamError, request: ExecuteRequest) -> None:
        """A closed door is no answer. Name the publishers that hold the same company fact."""
        shut = isinstance(error, NetworkRefused | UpstreamRateLimited)
        if not shut and error.upstream_status not in (401, 403):
            return
        others = other_routes(f"{request.provider}:{request.capability}")
        if others and (error.details is None or isinstance(error.details, dict)):
            error.details = {"other_sources": list[JsonValue](others), **(error.details or {})}

    async def execute_coalesced(
        self, request: ExecuteRequest, *, request_id: str
    ) -> ExecuteResponse:
        """Execute with per-key singleflight so concurrent cache misses share one call.

        Callers that wait for the same read get a copy of its answer, also when a part of it is
        missing. Their lifetimes can differ, because the answer is new when they get it.
        A lifetime of 0 asks for a read that begins after the call, so such a caller never joins.
        """
        ttl = self._resolve_ttl(request.cache_ttl_seconds)
        if ttl <= 0:
            return await self.execute(request, request_id=request_id)
        cache_key = self._cache_key(request.provider, request.capability, request.options)

        joined = True

        async def run() -> ExecuteResponse:
            nonlocal joined
            joined = False
            return await self.execute(request, request_id=request_id)

        # A kept answer can be too old for the next caller, who looks for itself.
        response = await self._singleflight.run(
            cache_key, run, shares=lambda answer: not answer.provenance.cache_hit
        )
        if joined:
            response.provenance.cache_hit = True
        return response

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
