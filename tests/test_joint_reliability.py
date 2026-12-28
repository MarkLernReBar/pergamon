"""Failure states and freshness on every public surface. Cases X5 and X7.

A real empty result, a publisher that is down, a reply in a wrong shape, a missing setting and an
answer with one source missing must never look alike. A failed read must not hide a source that is
back, and must not move the time of the last real read. Every test counts publisher requests.
"""

from __future__ import annotations

import asyncio
import functools
import json
import socket
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from providers.test_domain_registration import RDAP, record
from pydantic import BaseModel
from redis.exceptions import WatchError

import pergamon.cli as cli
import pergamon.gateway as gateway_module
import pergamon.watch as watch_module
from pergamon.app import create_app
from pergamon.cache import CacheStore, MemoryCache, RedisCache
from pergamon.catalog import Catalog
from pergamon.client import Client, ClientError
from pergamon.config import Settings
from pergamon.contracts import (
    AdapterResult,
    BatchExecuteRequest,
    CapabilityDescriptor,
    ExecuteRequest,
    ExecuteResponse,
    ProviderDescriptor,
    SourceProvenance,
)
from pergamon.errors import (
    CacheUnavailable,
    PergamonError,
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
)
from pergamon.gateway import Gateway
from pergamon.http import (
    HttpGateway,
    count_reads,
    ensure_success,
    note_held,
    note_unread,
    replaceable,
)
from pergamon.local import AsyncLocal
from pergamon.manifest import DeclarativeAdapter, load_manifests
from pergamon.mcp_server import build_mcp_server
from pergamon.primitives import Observation
from pergamon.providers import bulk_files, snapshots
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.providers.domain_registration import DomainRegistrationAdapter
from pergamon.providers.opendata import SocrataAdapter
from pergamon.providers.portals import PortalAdapter
from pergamon.providers.portals import Publisher as Portal
from pergamon.providers.public_procurement_bids import PublicProcurementBidsAdapter
from pergamon.providers.technographics import TrustCenterAdapter
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research, SourceResult
from pergamon.sessions import Objective, SessionStore
from pergamon.watch import WatchResult, WatchState, watch_once
from pergamon.web_evidence import WebObservation
from pergamon.workflow_models import parse_workflow_request

WORK = {"DOI": "10.5555/example", "title": ["Example work"], "type": "journal-article"}
SEARCH: dict[str, Any] = {
    "provider": "crossref",
    "capability": "works.search",
    "options": {"query": "example", "limit": 1},
}
NYC, LA = "data.cityofnewyork.us", "data.lacity.org"
BID = {
    "request_id": "20261217024",
    "pin": "83627Y0165",
    "short_title": "Example roof repair",
    "agency_name": "Finance",
    "type_of_notice_description": "Solicitation",
    "start_date": "2026-12-24T00:00:00.000",
    "end_date": "2027-01-24T00:00:00.000",
    "due_date": "2027-01-25T17:00:00.000",
}


def works(*items: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200, json={"message": {"items": list(items), "total-results": len(items)}}
    )


class Publisher:
    """A publisher that is told what to answer next and counts what it is asked."""

    def __init__(self, reply: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.reply = reply or (lambda request: works())
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url.host)
        return self.reply(request)

    def says(self, status: int, **answer: Any) -> None:
        self.reply = lambda request: httpx.Response(status, **answer)

    def times_out(self) -> None:
        def late(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("late", request=request)

        self.reply = late

    def count(self) -> int:
        """Requests since the last count."""
        asked, self.asked = len(self.asked), []
        return asked


class FakeRedis:
    """One server. Several caches can share it, as processes do. ``changes`` serves WATCH."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.ends: dict[str, int] = {}
        self.changes: Counter[str] = Counter()
        self.micros = 1_800_000_000_000_000

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str | int, ex: int) -> None:
        self.values[key], self.ends[key] = str(value), ex
        self.changes[key] += 1

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)
        self.changes[key] += 1

    async def time(self) -> tuple[int, int]:
        self.micros += 1_000
        return divmod(self.micros, 1_000_000)

    def pipeline(self) -> FakePipeline:
        return FakePipeline(self)

    async def aclose(self) -> None:
        return None


class FakePipeline:
    def __init__(self, server: FakeRedis) -> None:
        self.server = server
        self.seen: dict[str, int] = {}
        self.queued: list[Any] = []

    async def __aenter__(self) -> FakePipeline:
        return self

    async def __aexit__(self, *error: object) -> None:
        return None

    async def watch(self, key: str) -> None:
        self.seen, self.queued = {key: self.server.changes[key]}, []

    async def get(self, key: str) -> str | None:
        value = await self.server.get(key)
        await asyncio.sleep(0)  # Another process can write here.
        return value

    def multi(self) -> None:
        return None

    def set(self, key: str, value: str | int, ex: int) -> None:
        self.queued.append(functools.partial(self.server.set, key, value, ex))

    def delete(self, key: str) -> None:
        self.queued.append(functools.partial(self.server.delete, key))

    async def execute(self) -> None:
        if any(self.server.changes[key] != seen for key, seen in self.seen.items()):
            raise WatchError("Watched variable changed.")
        for write in self.queued:
            await write()


def redis_cache(server: FakeRedis | None = None) -> RedisCache:
    cache = RedisCache("redis://unused")
    cache._redis = server or FakeRedis()  # type: ignore[assignment]
    return cache


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", staticmethod(lambda attempt: 0.0))


@pytest.fixture(params=["memory", "redis"])
def cache(request: pytest.FixtureRequest) -> CacheStore:
    return MemoryCache() if request.param == "memory" else redis_cache()


def http_for(settings: Settings, publisher: Publisher) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(publisher), resolve_dns=False)


def gateway_for(
    settings: Settings, http: HttpGateway, cache: CacheStore, *adapters: SourceAdapter
) -> Gateway:
    registry = ProviderRegistry([*adapters] or [CrossrefAdapter(http)])
    return Gateway(settings=settings, registry=registry, http=http, cache=cache)


class NoOptions(BaseModel):
    pass


class Source(SourceAdapter):
    """A source whose answer a test writes."""

    provider_id = "example-source"

    def __init__(self, answer: Callable[[], Any]) -> None:
        self.answer = answer
        self.runs = 0
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Example",
            description="Example",
            homepage="https://example.org",
            capabilities=(
                CapabilityDescriptor(id="rows.list", summary="Rows", input_model=NoOptions),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        self.runs += 1
        result = self.answer()
        return await result if asyncio.iscoroutine(result) else result


ROWS = ExecuteRequest(provider="example-source", capability="rows.list")


def rows(**more: Any) -> AdapterResult:
    return AdapterResult(data={"rows": [1]}, source_urls=["https://example.org/rows"], **more)


# X5. One key through empty, outage, wrong shape and recovery


async def test_x5_every_state_of_one_key_is_distinct_and_recovery_is_seen_at_once(
    settings: Settings, cache: CacheStore
) -> None:
    publisher = Publisher()
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, cache)
    request = ExecuteRequest(**SEARCH, cache_ttl_seconds=None)

    async def failure() -> tuple[str, int | None, bool]:
        with pytest.raises(PergamonError) as caught:
            await gateway.execute_coalesced(request, request_id="x5")
        return caught.value.code, caught.value.upstream_status, caught.value.retryable

    publisher.says(503)
    assert await failure() == ("upstream_error", 503, True)
    assert publisher.count() == 4, "One read and three retries"
    publisher.says(200, html="<h1>Blocked</h1>")
    assert await failure() == ("upstream_error", 200, True)
    assert publisher.count() == 1
    publisher.says(200, json={"status": "moved"})
    assert (await failure())[0] == "upstream_error"
    assert publisher.count() == 1
    publisher.times_out()
    assert await failure() == ("upstream_error", None, True)
    assert publisher.count() == 4

    publisher.reply = lambda request: works()
    empty = await gateway.execute_coalesced(request, request_id="x5")
    assert empty.data["count"] == 0 and not empty.partial and not empty.primitives
    assert empty.provenance.failed_reads == 0 and publisher.count() == 1
    # A real empty answer is kept. The next caller does not ask the publisher again.
    publisher.reply = lambda request: works(WORK)
    again = await gateway.execute_coalesced(request, request_id="x5")
    assert again.provenance.cache_hit and again.data == empty.data and publisher.count() == 0
    fresh = await gateway.execute_coalesced(
        request.model_copy(update={"cache_ttl_seconds": 0}), request_id="x5"
    )
    assert len(fresh.primitives) == 1 and publisher.count() == 1
    await http.close()


async def test_x5_a_rate_limit_names_its_wait_and_later_calls_do_not_ask(settings) -> None:
    publisher = Publisher()
    publisher.says(429, headers={"Retry-After": "120"})
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, MemoryCache())
    for sent in (1, 0):
        with pytest.raises(UpstreamRateLimited) as caught:
            await gateway.execute(ExecuteRequest(**SEARCH), request_id="x5")
        assert caught.value.retryable and 0 < int(caught.value.headers["Retry-After"]) <= 120
        assert publisher.count() == sent
    # The wait is over and the publisher is back. The same call brings the answer.
    http._cooldown_until.clear()
    publisher.reply = lambda request: works(WORK)
    assert (await gateway.execute(ExecuteRequest(**SEARCH), request_id="x5")).primitives
    assert publisher.count() == 1
    await http.close()


async def test_x5_a_body_with_broken_compression_is_an_upstream_error(settings) -> None:
    publisher = Publisher()
    publisher.says(200, headers={"Content-Encoding": "gzip"}, stream=httpx.ByteStream(b"no gzip"))
    http = http_for(settings, publisher)
    with pytest.raises(UpstreamError, match="could not be read"):
        await gateway_for(settings, http, MemoryCache()).execute(
            ExecuteRequest(**SEARCH), request_id="x5"
        )
    assert publisher.count() == 1
    await http.close()


# X5. One source of several is missing


def bids(
    settings: Settings, publisher: Publisher, cache: CacheStore
) -> tuple[Gateway, HttpGateway]:
    http = http_for(settings, publisher)
    return gateway_for(settings, http, cache, PublicProcurementBidsAdapter(http)), http


@pytest.mark.parametrize("ttl", [None, 3_600])
async def test_x5_a_source_that_is_back_is_not_hidden_by_the_answer_without_it(
    settings: Settings, cache: CacheStore, ttl: int | None
) -> None:
    publisher = Publisher()
    gateway, http = bids(settings, publisher, cache)
    request = ExecuteRequest(
        provider="public-procurement-bids",
        capability="bids.search",
        options={"notice_type": "solicitation", "limit": 5},
        cache_ttl_seconds=ttl,
    )

    def one_down(request: httpx.Request) -> httpx.Response:
        if request.url.host == NYC:
            return httpx.Response(200, json=[BID])
        return httpx.Response(503) if request.url.host == LA else httpx.Response(200, json=[])

    publisher.reply = one_down
    first = await gateway.execute_coalesced(request, request_id="x5")
    assert first.data["returned"] == 1, "The good source stays usable"
    assert first.data["warnings"] and first.provenance.failed_reads == 1
    assert publisher.asked.count(LA) == 4
    others = publisher.count() - 4

    publisher.reply = lambda request: httpx.Response(
        200, json=[BID] if request.url.host == NYC else []
    )
    second = await gateway.execute_coalesced(request, request_id="x5")
    assert not second.provenance.cache_hit and "warnings" not in second.data
    assert second.provenance.failed_reads == 0 and publisher.count() == others + 1
    third = await gateway.execute_coalesced(request, request_id="x5")
    assert third.provenance.cache_hit and publisher.count() == 0
    await http.close()


@pytest.mark.parametrize("marked", [{"partial": True}, {"cache_ttl_seconds": 0}])
async def test_x5_an_answer_that_its_source_calls_partial_is_never_kept(
    settings: Settings, cache: CacheStore, marked: dict[str, Any]
) -> None:
    source = Source(lambda: rows(**marked))
    http = http_for(settings, Publisher())
    gateway = gateway_for(settings, http, cache, source)
    request = ROWS.model_copy(update={"cache_ttl_seconds": 3_600})
    first = await gateway.execute(request, request_id="x5")
    assert first.partial is bool(marked.get("partial"))
    source.answer = rows
    second = await gateway.execute(request, request_id="x5")
    assert not second.partial and not second.provenance.cache_hit and source.runs == 2
    await http.close()


async def test_x5_one_broken_source_does_not_take_down_the_batch(settings: Settings) -> None:
    """A reply in a new shape can break an adapter. The other answers must survive."""
    publisher = Publisher(lambda request: works(WORK))
    http = http_for(settings, publisher)

    def broken() -> AdapterResult:
        return {"rows": None}["records"]  # type: ignore[return-value]

    gateway = gateway_for(settings, http, MemoryCache(), CrossrefAdapter(http), Source(broken))
    good = ExecuteRequest(**SEARCH)
    result = await gateway.execute_batch(
        BatchExecuteRequest(calls=[good, ROWS, good.model_copy(update={"provider": "nobody"})]),
        request_id="x5",
    )
    assert [item.success for item in result.items] == [True, False, False]
    assert result.items[0].response and result.items[0].response.primitives
    errors = [item.error for item in result.items[1:]]
    assert [error.code for error in errors if error] == ["internal_error", "provider_not_found"]
    assert errors[0] and not errors[0].retryable and "records" not in errors[0].message
    assert publisher.count() == 1
    await http.close()


async def test_x5_a_deadline_inside_a_source_says_so(settings: Settings) -> None:
    def late() -> AdapterResult:
        raise TimeoutError

    http = http_for(settings, Publisher())
    with pytest.raises(PergamonError) as caught:
        await gateway_for(settings, http, MemoryCache(), Source(late)).execute(
            ROWS, request_id="x5"
        )
    assert (caught.value.code, caught.value.retryable) == ("deadline_exceeded", True)
    await http.close()


# X5. Callers that arrive together, and callers that leave


async def test_x5_one_cancelled_caller_does_not_change_the_answer_of_another(
    settings: Settings, cache: CacheStore
) -> None:
    started = asyncio.Event()

    async def slow(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        started.set()
        await asyncio.sleep(0.05)
        return works(WORK)

    sent: list[str] = []
    http = HttpGateway(settings, transport=httpx.MockTransport(slow), resolve_dns=False)
    gateway = gateway_for(settings, http, cache)
    call = ExecuteRequest(**SEARCH)
    leaves, stays = (
        asyncio.create_task(gateway.execute_coalesced(call, request_id=name)) for name in "ab"
    )
    await started.wait()
    leaves.cancel()
    with pytest.raises(asyncio.CancelledError):
        await leaves
    answer = await stays
    assert len(answer.primitives) == 1 and not answer.provenance.cache_hit and len(sent) == 2
    # A caller that gives up while it waits does not stop the one that reads.
    fresh = call.model_copy(update={"options": {"query": "other", "limit": 1}})
    started.clear()
    reads = asyncio.create_task(gateway.execute_coalesced(fresh, request_id="c"))
    await started.wait()
    waits = asyncio.create_task(gateway.execute_coalesced(fresh, request_id="d"))
    await asyncio.sleep(0)
    waits.cancel()
    assert (await reads).primitives and len(sent) == 3
    await http.close()


async def test_x5_callers_that_wait_for_a_failed_read_share_its_error(settings: Settings) -> None:
    async def down(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.host)
        await asyncio.sleep(0.01)
        return httpx.Response(503)

    sent: list[str] = []
    http = HttpGateway(settings, transport=httpx.MockTransport(down), resolve_dns=False)
    gateway = gateway_for(settings, http, MemoryCache())
    call = ExecuteRequest(**SEARCH)
    batch = await gateway.execute_batch(BatchExecuteRequest(calls=[call] * 5), request_id="x5")
    assert [item.error.code for item in batch.items if item.error] == ["upstream_error"] * 5
    assert len(sent) == 4, "Five callers together cost one read with its retries"
    # The error is not kept. A later call asks the publisher again.
    with pytest.raises(UpstreamError):
        await gateway.execute_coalesced(call, request_id="x5")
    assert len(sent) == 8 and not gateway._singleflight._flights
    await http.close()


async def test_x5_callers_that_wait_for_a_partial_answer_share_it(settings: Settings) -> None:
    """One publisher is down. Five callers together ask each address once, with its retries."""
    down = True

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.host == LA and down:
            return httpx.Response(503)
        return httpx.Response(200, json=[BID] if request.url.host == NYC else [])

    publisher = Publisher(reply)
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, MemoryCache(), PublicProcurementBidsAdapter(http))
    call = ExecuteRequest(
        provider="public-procurement-bids",
        capability="bids.search",
        options={"notice_type": "solicitation", "limit": 5},
    )
    batch = await gateway.execute_batch(BatchExecuteRequest(calls=[call] * 5), request_id="x5")
    answers = [item.response for item in batch.items if item.response]
    assert len(answers) == 5 and all(answer.partial for answer in answers)
    assert publisher.asked.count(LA) == 4 and publisher.asked.count(NYC) == 1
    # One of them read the source. The others say that they did not.
    assert sorted(answer.provenance.cache_hit for answer in answers) == [False] + [True] * 4
    assert len({answer.provenance.fetched_at for answer in answers}) == 1
    # Each caller has its own copy.
    before = answers[1].model_dump()
    answers[0].data.clear()  # type: ignore[union-attr]
    answers[2].primitives[0].title = "Changed"
    assert answers[1].model_dump() == before and answers[1].primitives[0].title != "Changed"
    # The answer is not kept. A later call asks again and gets the whole answer.
    down = False
    publisher.count()
    later = await gateway.execute_coalesced(call, request_id="x5")
    assert not later.partial and not later.provenance.cache_hit
    assert publisher.asked.count(LA) == 1 and not gateway._singleflight._flights
    await http.close()


class Turns:
    """A source that answers when a test says so. Each answer holds the number of its read."""

    def __init__(self, partial: bool = True) -> None:
        self.partial = partial
        self.begun = 0
        self.go = asyncio.Event()

    async def __call__(self) -> AdapterResult:
        self.begun += 1
        number = self.begun
        await self.go.wait()
        answer = rows(partial=self.partial)
        answer.data = {"read": number}
        return answer


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.mark.parametrize("partial", [True, False])
async def test_x7_who_shares_a_read_and_who_gets_a_new_one(settings: Settings, partial) -> None:
    http = http_for(settings, Publisher())
    turns = Turns(partial)
    gateway = gateway_for(settings, http, MemoryCache(), Source(turns))

    def ask(lifetime: int | None) -> asyncio.Task[ExecuteResponse]:
        call = ROWS.model_copy(update={"cache_ttl_seconds": lifetime})
        return asyncio.create_task(gateway.execute_coalesced(call, request_id="x7"))

    first = ask(None)
    await settle()
    # The lifetime says how old a kept answer may be. The read under way is new for all of them.
    waiting = [ask(1), ask(3600), ask(None)]
    # A lifetime of 0 asks for a read that starts after the call. It joins no other read.
    own = [ask(0), ask(0)]
    await settle()
    assert turns.begun == 3
    turns.go.set()
    assert (await first).data == {"read": 1}
    assert [(await one).data for one in waiting] == [{"read": 1}] * 3
    assert sorted([(await one).data["read"] for one in own]) == [2, 3]
    assert turns.begun == 3
    await http.close()


async def test_x5_after_a_cancelled_read_the_others_share_the_next_one(settings: Settings) -> None:
    http = http_for(settings, Publisher())
    turns = Turns()
    gateway = gateway_for(settings, http, MemoryCache(), Source(turns))
    callers = [
        asyncio.create_task(gateway.execute_coalesced(ROWS, request_id="x5")) for _ in range(4)
    ]
    await settle()
    callers[0].cancel()
    callers[2].cancel()
    await settle()
    assert turns.begun == 2 and callers[0].cancelled() and callers[2].cancelled()
    turns.go.set()
    assert [(await callers[at]).data for at in (1, 3)] == [{"read": 2}] * 2
    assert turns.begun == 2
    await http.close()


async def test_x7_a_kept_answer_is_shared_only_with_callers_that_accept_its_age(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SlowCache(MemoryCache):
        async def get(self, key: str) -> Any:
            await asyncio.sleep(0)
            return await super().get(key)

    http = http_for(settings, Publisher())
    source = Source(rows)
    gateway = gateway_for(settings, http, SlowCache(), source)
    await gateway.execute(ROWS, request_id="x7")

    class Later(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(tz) + timedelta(seconds=30)

    monkeypatch.setattr(gateway_module, "datetime", Later)
    strict = ROWS.model_copy(update={"cache_ttl_seconds": 5})
    old, new = await asyncio.gather(
        gateway.execute_coalesced(ROWS, request_id="a"),
        gateway.execute_coalesced(strict, request_id="b"),
    )
    assert old.provenance.cache_hit and not new.provenance.cache_hit and source.runs == 2
    await http.close()


async def test_x5_a_caller_that_changes_its_answer_does_not_change_the_kept_one(
    settings: Settings, cache: CacheStore
) -> None:
    kept = {"rows": [{"name": "Example"}]}
    await cache.set("key", kept, 60)
    kept["rows"].clear()
    first: Any = await cache.get("key")
    assert first == {"rows": [{"name": "Example"}]}
    first["rows"][0]["name"] = "Changed"
    assert await cache.get("key") == {"rows": [{"name": "Example"}]}

    publisher = Publisher(lambda request: works(WORK))
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, cache)
    answers = [await gateway.execute(ExecuteRequest(**SEARCH), request_id="x5") for _ in range(2)]
    title = answers[0].primitives[0].title
    for answer in answers:
        answer.data["count"] = 99
        answer.primitives[0].title = "Changed"
    last = await gateway.execute(ExecuteRequest(**SEARCH), request_id="x5")
    assert last.data["count"] == 1 and last.primitives[0].title == title
    assert publisher.count() == 1
    await http.close()


# X5 and X7. How long an answer is kept, and for whom


async def test_x7_a_long_lifetime_of_one_caller_does_not_age_the_answer_of_another(
    settings: Settings, cache: CacheStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return now

    monkeypatch.setattr(gateway_module, "datetime", Clock)
    publisher = Publisher(lambda request: works(WORK))
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, cache)

    async def ask(ttl: int | None) -> ExecuteResponse:
        return await gateway.execute(ExecuteRequest(**SEARCH, cache_ttl_seconds=ttl), request_id="")

    first = await ask(86_400)
    now += timedelta(seconds=59)
    held = await ask(None)
    assert held.provenance.cache_hit and held.provenance.fetched_at == first.provenance.fetched_at
    assert not (await ask(30)).provenance.cache_hit and publisher.count() == 2
    await ask(86_400)
    now += timedelta(seconds=61)  # Past the 60 seconds that are the default of these settings.
    assert (await ask(86_400)).provenance.cache_hit and publisher.count() == 0
    late = await ask(None)
    assert not late.provenance.cache_hit and late.provenance.fetched_at == now
    assert publisher.count() == 1
    await http.close()


async def test_x5_an_entry_of_another_version_is_read_again(
    settings: Settings, cache: CacheStore
) -> None:
    publisher = Publisher(lambda request: works(WORK))
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, cache)
    key = gateway._cache_key(SEARCH["provider"], SEARCH["capability"], SEARCH["options"])
    await cache.set(key, {"provider": "crossref", "rows": "an older layout"}, 60)
    answer = await gateway.execute(ExecuteRequest(**SEARCH), request_id="x5")
    assert answer.primitives and not answer.provenance.cache_hit and publisher.count() == 1
    again = await gateway.execute(ExecuteRequest(**SEARCH), request_id="x5")
    assert again.provenance.cache_hit and publisher.count() == 0
    await http.close()


async def test_x7_a_file_held_in_memory_keeps_the_time_of_its_real_read(settings: Settings) -> None:
    """An adapter that holds a file for a day must not report every answer as read now."""
    read_at = datetime.now(UTC) - timedelta(hours=20)
    publisher = Publisher()
    http = http_for(settings, publisher)

    async def held() -> AdapterResult:
        note_held(read_at)
        note_held(read_at + timedelta(hours=1))
        return rows()

    async def attempted() -> AdapterResult:
        with pytest.raises(UpstreamError):
            await http.get("https://example.org/rows", allowed_hosts=("example.org",))
        return await held()

    async def both() -> AdapterResult:
        await asyncio.gather(
            *(http.get("https://example.org/a", allowed_hosts=("example.org",)) for _ in range(2))
        )
        return await held()

    source = Source(held)
    gateway = gateway_for(settings, http, MemoryCache(), source)
    fresh = ROWS.model_copy(update={"cache_ttl_seconds": 0})
    answer = (await gateway.execute(fresh, request_id="x7")).provenance
    assert answer.fetched_at == answer.oldest_read_at == read_at
    # The attempt failed, so the time of the last real read stays.
    source.answer = attempted
    publisher.times_out()
    answer = (await gateway.execute(fresh, request_id="x7")).provenance
    assert answer.fetched_at == read_at and answer.failed_reads == 1
    source.answer, publisher.reply = both, lambda request: works()
    answer = (await gateway.execute(fresh, request_id="x7")).provenance
    assert answer.fetched_at > read_at == answer.oldest_read_at and answer.failed_reads == 0
    # A kept answer is served without asking the source again, however old its file is.
    source.answer = held
    source.runs = 0
    for _ in range(2):
        kept = await gateway.execute(ROWS, request_id="x7")
        assert kept.provenance.fetched_at == read_at
    assert source.runs == 1 and kept.provenance.cache_hit
    await http.close()


def test_x7_reads_of_inner_work_count_for_the_outer_answer() -> None:
    day = datetime(2026, 12, 1, tzinfo=UTC)
    with count_reads() as outer:
        note_held(day + timedelta(days=1))
        with count_reads() as inner:
            note_held(day)
        assert inner.held_since == day
    assert outer.held_since == day
    note_held(day)  # Outside an answer it does nothing.


# X5. Manifest sources


def manifest_adapter(name: str, http: HttpGateway) -> DeclarativeAdapter:
    return DeclarativeAdapter(next(m for m in load_manifests() if m.id == name), http)


async def test_x5_a_manifest_source_tells_another_shape_from_an_empty_list(settings) -> None:
    publisher = Publisher()
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, MemoryCache(), manifest_adapter("npmjs", http))
    call = ExecuteRequest(
        provider="npmjs", capability="packages.search", options={"query": "example"}
    )
    for reply in ({"status": "moved", "version": 3}, {}, [], None):
        publisher.says(200, content=json.dumps(reply))
        with pytest.raises(UpstreamError, match="not an empty result"):
            await gateway.execute(call, request_id="x5")
    publisher.says(200, json={"objects": [], "total": 0})
    assert (await gateway.execute(call, request_id="x5")).page.total == 0
    assert publisher.count() == 5
    await http.close()


async def test_x5_a_manifest_can_say_that_an_empty_object_means_no_match(settings) -> None:
    publisher = Publisher()
    publisher.says(200, json={})
    http = http_for(settings, publisher)
    manifest = next(m for m in load_manifests() if m.id == "osv")
    said = manifest.model_copy(deep=True)
    query = next(c for c in said.capabilities if c.id == "vulnerabilities.query")
    query.response.empty_object = True
    adapter = DeclarativeAdapter(said, http)
    options = {"package": "example", "ecosystem": "PyPI", "version": "1.0"}
    model = adapter.capability(query.id).input_model.model_validate(options)
    result = await adapter.execute(query.id, model, request_id="x5")
    assert result.data == {"vulnerabilities": [], "count": 0} and not result.primitives
    await http.close()


SECRET = "canary-secret-value"
OPINIONS = {
    "provider": "courtlistener",
    "capability": "opinions.search",
    "options": {"query": "example"},
}


async def test_x5_a_missing_token_names_the_setting_and_never_a_value(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    publisher = Publisher()
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, MemoryCache(), manifest_adapter("courtlistener", http))
    call = ExecuteRequest(**OPINIONS)
    monkeypatch.delenv("PERGAMON_COURTLISTENER_TOKEN", raising=False)
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_COURTLISTENER_TOKEN") as caught:
        await gateway.execute(call, request_id="x5")
    assert not caught.value.retryable and publisher.count() == 0
    # Once it is set, the same call works. No answer, error or log repeats the value.
    monkeypatch.setenv("PERGAMON_COURTLISTENER_TOKEN", SECRET)
    said = []
    for status, body in ((401, {"detail": "bad"}), (503, {}), (200, {"results": [], "count": 0})):
        publisher.says(status, json=body)
        batch = await gateway.execute_batch(BatchExecuteRequest(calls=[call]), request_id="x5")
        said.append(batch.model_dump_json())
        assert batch.items[0].success is (status == 200)
    assert SECRET not in "".join(said) + caplog.text
    await http.close()


# X5. The same states on each public surface

STATES = ("empty", "found", "outage", "malformed", "rate_limited", "timeout", "not_configured")
EXPECTED = {
    "outage": ("upstream_error", 503, None),
    "malformed": ("upstream_error", 200, None),
    "rate_limited": ("upstream_rate_limited", 429, 120),
    "timeout": ("upstream_error", None, None),
    "not_configured": ("provider_not_configured", None, None),
}
HTTP_STATUS = {"rate_limited": 429, "not_configured": 503}


def stage(publisher: Publisher, state: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.delenv("PERGAMON_COURTLISTENER_TOKEN", raising=False)
    if state == "empty":
        publisher.reply = lambda request: works()
    elif state == "found":
        publisher.reply = lambda request: works(WORK)
    elif state == "outage":
        publisher.says(503)
    elif state == "malformed":
        publisher.says(200, html="<h1>Blocked</h1>")
    elif state == "rate_limited":
        publisher.says(429, headers={"Retry-After": "120"})
    elif state == "timeout":
        publisher.times_out()
    return OPINIONS if state == "not_configured" else SEARCH


def told(error: dict[str, Any]) -> tuple[str, int | None, int | None]:
    return error["code"], error.get("upstream_status"), error.get("retry_after_seconds")


@pytest.mark.parametrize("state", STATES)
def test_x5_http_status_and_body(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    publisher = Publisher()
    call = stage(publisher, state, monkeypatch)
    app = create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    with TestClient(app) as api:
        reply = api.post("/v1/scrape", json=call)
        body = reply.json()
        records = api.post("/v1/records", json={"calls": [call]}).json()
        batch = api.post("/v1/batch", json={"calls": [call]}).json()["items"][0]
    if state in ("empty", "found"):
        assert reply.status_code == 200 and body["success"] and not body["partial"]
        assert len(body["primitives"]) == (state == "found")
        assert records["status"] == ("complete" if state == "found" else "empty")
        assert batch["success"] and publisher.count() == 1
        return
    assert reply.status_code == HTTP_STATUS.get(state, 502)
    assert body["success"] is False and told(body["error"]) == EXPECTED[state]
    assert reply.headers.get("Retry-After") == ("120" if state == "rate_limited" else None)
    assert records["status"] == "failed" and records["record_count"] == 0
    assert told(records["sources"][0]["error"])[0] == EXPECTED[state][0]
    assert bool(records["retry_calls"]) is (state != "not_configured")
    assert not batch["success"] and batch["error"]["code"] == EXPECTED[state][0]


@pytest.mark.parametrize("state", STATES)
def test_x5_command_line_exit_codes_and_json(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
) -> None:
    publisher = Publisher()
    call = stage(publisher, state, monkeypatch)
    monkeypatch.setattr(cli, "Settings", lambda: settings)
    monkeypatch.setattr(
        cli,
        "HttpGateway",
        functools.partial(HttpGateway, transport=httpx.MockTransport(publisher), resolve_dns=False),
    )
    options = ["--options", json.dumps(call["options"])]
    code = cli.main(["call", call["provider"], call["capability"], *options])
    said = capsys.readouterr()
    compact = cli.main(["call", call["provider"], call["capability"], *options, "--compact"])
    records = json.loads(capsys.readouterr().out)
    if state in ("empty", "found"):
        assert code == 0 and not json.loads(said.out)["partial"]
        assert len(json.loads(said.out)["primitives"]) == (state == "found")
        assert compact == (0 if state == "found" else 4)
        assert records["status"] == ("complete" if state == "found" else "empty")
        return
    assert (code, compact, said.out) == (1, 1, "")
    assert told(json.loads(said.err)) == EXPECTED[state]
    assert told(records["sources"][0]["error"]) == EXPECTED[state]


@pytest.mark.parametrize("state", STATES)
async def test_x5_mcp_tools_and_local(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    publisher = Publisher()
    call = stage(publisher, state, monkeypatch)
    http = http_for(settings, publisher)
    registry = ProviderRegistry([CrossrefAdapter(http), manifest_adapter("courtlistener", http)])
    cache = MemoryCache()
    server = build_mcp_server(
        settings=settings,
        http=http,
        cache=cache,
        registry=registry,
        gateway=Gateway(settings=settings, registry=registry, http=http, cache=cache),
        catalog=Catalog.load(),
    )

    async def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result: Any = await server.call_tool(name, arguments)
        return result[1] if isinstance(result, tuple) else json.loads(result[0].text)

    one = await tool("execute", call)
    many = await tool("read_records", {"calls": [call]})
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        evidence = await local.read_records(RecordCall(**call))
    if state in ("empty", "found"):
        assert one["success"] and len(one["primitives"]) == (state == "found")
        assert many["status"] == evidence.status == ("complete" if state == "found" else "empty")
    else:
        assert one["success"] is False and told(one["error"]) == EXPECTED[state]
        assert many["status"] == evidence.status == "failed"
        assert evidence.sources[0].error
        assert told(evidence.sources[0].error.model_dump()) == EXPECTED[state]
    await http.close()


def test_x5_the_python_client_keeps_what_the_server_said(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    error = {
        "code": "upstream_rate_limited",
        "message": "Example rate-limited the request",
        "retryable": True,
        "upstream_status": 429,
        "retry_after_seconds": 120,
        "a_field_of_a_later_version": 1,
    }
    body = {"success": False, "error": error, "request_id": "one"}
    task = {"workflow": "paper", "inputs": {"doi": "10.5555/example"}}
    with Client(transport=httpx.MockTransport(lambda r: httpx.Response(429, json=body))) as client:
        with pytest.raises(ClientError) as caught:
            client.run_workflow(task)
    said = caught.value
    assert said.error and told(said.error.model_dump()) == ("upstream_rate_limited", 429, 120)
    assert said.retryable and said.headers == {"Retry-After": "120"}
    assert said.code == "client_error", "The name of this exception stays"
    with Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))) as client:
        with pytest.raises(ClientError) as caught:
            client.run_workflow(task)
    assert caught.value.error is None and not caught.value.retryable


def test_x5_one_failed_source_beside_a_good_one_in_read_records(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PERGAMON_COURTLISTENER_TOKEN", raising=False)
    publisher = Publisher(lambda request: works(WORK))
    other = {**SEARCH, "options": {"query": "down", "limit": 1}}
    app = create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    good = works(WORK)
    publisher.reply = lambda request: (
        httpx.Response(503) if "down" in str(request.url) else httpx.Response(200, json=good.json())
    )
    with TestClient(app) as api:
        both = api.post("/v1/records", json={"calls": [other, SEARCH, OPINIONS]}).json()
        first = api.post(
            "/v1/records", json={"calls": [other, SEARCH, OPINIONS], "first_available": True}
        ).json()
        publisher.count()
        publisher.reply = lambda request: works()
        retried = api.post("/v1/records", json={"calls": both["retry_calls"]}).json()
    assert both["status"] == "partial" and both["record_count"] == 1
    assert [s["status"] for s in both["sources"]] == ["error", "ok", "error"]
    # Only the outage is worth another try. The missing setting is not.
    assert [c["options"]["query"] for c in both["retry_calls"]] == ["down"]
    assert first["status"] == "partial"
    assert [s["status"] for s in first["sources"]] == ["error", "ok"]
    assert retried["status"] == "empty" and publisher.count() == 1


# X7. What a watched recipe and a saved session confirm

GREENHOUSE = "boards-api.greenhouse.io"
HIRING = parse_workflow_request(
    {"workflow": "hiring", "inputs": {"provider": "greenhouse", "board": "sample"}}
)


def board(*jobs: tuple[int, str]) -> Callable[[httpx.Request], httpx.Response]:
    listed = [
        {
            "id": number,
            "title": title,
            "absolute_url": f"https://boards.greenhouse.io/sample/jobs/{number}",
            "updated_at": "2026-12-15T10:00:00-05:00",
            "location": {"name": "Springfield"},
        }
        for number, title in jobs
    ]
    return lambda request: httpx.Response(200, json={"jobs": listed})


@pytest.mark.parametrize("compact", [False, True])
async def test_x5_the_tools_tell_an_agent_how_to_read_a_gap(settings: Settings, compact) -> None:
    http = http_for(settings, Publisher())
    registry = ProviderRegistry([CrossrefAdapter(http)])
    cache = MemoryCache()
    server = build_mcp_server(
        settings=settings,
        http=http,
        cache=cache,
        registry=registry,
        gateway=Gateway(settings=settings, registry=registry, http=http, cache=cache),
        catalog=Catalog.load(),
        compact=compact,
    )
    told = {tool.name: tool.description or "" for tool in await server.list_tools()}
    assert "partial=true" in told["execute"] and "provenance.failed_reads" in told["execute"]
    assert "unknown, not absent" in told["execute"]
    assert "not when provenance.retry_helps is false" in told["execute"]
    assert "page.next_cursor" in told["execute"]
    assert "not_shown" in told["read_records"]
    # The fields have these names in the answers.
    assert "partial" in ExecuteResponse.model_fields
    assert "failed_reads" in SourceProvenance.model_fields
    assert "not_shown" in SourceResult.model_fields
    await http.close()


async def test_x7_watch_tells_unchanged_changed_withdrawn_and_unreachable(
    settings, tmp_path
) -> None:
    publisher = Publisher(board((1, "Driver"), (2, "Clerk")))
    state = tmp_path / "watch.json"
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:

        async def look() -> WatchResult:
            return await watch_once(local._service, HIRING, state)

        first = await look()
        assert first.baseline and first.confirmed_at and first.confirmed_at >= first.attempted_at
        same = await look()
        assert same.changes and same.changes.unchanged == 2 and not same.rows
        assert same.confirmed_at > first.confirmed_at, "A real read confirms it again"
        assert publisher.count() == 2

        kept = state.read_bytes()
        publisher.says(503)
        down = await look()
        assert (down.status, down.preserved, down.changes) == ("failed", True, None)
        assert down.attempted_at > same.confirmed_at == down.confirmed_at
        assert "upstream_error" in down.failures[0].error
        assert state.read_bytes() == kept and publisher.count() == 4

        publisher.reply = board((1, "Lead driver"))
        moved = await look()
        assert [row.change for row in moved.rows] == ["changed", "removed"]
        title = next(field for field in moved.rows[0].fields if field.field == "title")
        assert (title.old.value, title.new.value) == ("Driver", "Lead driver")
        assert title.old.fetched_at < title.new.fetched_at
        gone = next(field for field in moved.rows[1].fields if field.field == "title")
        assert gone.old.value == "Clerk" and gone.new is None and moved.confirmed_at

        publisher.reply = board()
        empty = await look()
        assert empty.status == "empty" and len(empty.changes.removed) == 1 and not empty.failures


async def test_x7_a_shorter_window_does_not_lose_or_confirm_what_it_left_out(
    settings: Settings, tmp_path
) -> None:
    """Three open jobs and a limit of two. What the window leaves out is neither gone nor new."""
    window = HIRING.model_copy(update={"limit": 2})
    publisher = Publisher(board((1, "Driver"), (2, "Clerk")))
    state = tmp_path / "watch.json"
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        await watch_once(local._service, window, state)
        publisher.reply = board((3, "Cook"), (1, "Driver"), (2, "Clerk"))
        crowded = await watch_once(local._service, window, state)
        assert len(crowded.changes.added) == 1 and not crowded.changes.removed
        assert len(crowded.changes.unobserved) == 1 and crowded.changes.unchanged == 1
        saved = WatchState.model_validate_json(state.read_text(encoding="utf-8"))
        assert len(saved.report.rows) == 3 and not saved.report.snapshot.exhaustive
        times = {
            saved.report.sources[row.fields["title"].source].provenance.fetched_at
            for row in saved.report.rows
        }
        assert len(times) == 2, "The row that was not seen keeps its earlier read"
        publisher.reply = board((1, "Driver"), (2, "Clerk"))
        back = await watch_once(local._service, window, state)
        assert not back.changes.added, "It was known all along"
        assert len(back.changes.removed) == 1 and back.changes.unchanged == 2


async def test_x7_a_partial_read_does_not_replace_the_baseline(
    settings: Settings, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source that lost a part of its answer has rows, but they confirm nothing new."""
    publisher = Publisher(board((1, "Driver"), (2, "Clerk")))
    state = tmp_path / "watch.json"
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        service = local._service
        first = await watch_once(service, HIRING, state)
        kept = state.read_bytes()
        publisher.reply = board((1, "Driver"))
        read = service.gateway.execute_coalesced

        async def with_a_hole(request: ExecuteRequest, *, request_id: str) -> ExecuteResponse:
            answer = await read(request, request_id=request_id)
            answer.provenance.failed_reads = 1
            return answer

        monkeypatch.setattr(service.gateway, "execute_coalesced", with_a_hole)
        holed = await watch_once(service, HIRING, state)
        assert holed.preserved and holed.failures[0].error.startswith("partial:")
        assert holed.confirmed_at == first.confirmed_at and state.read_bytes() == kept
        # A first baseline with a hole says so, because the next run can add old rows.
        other = tmp_path / "other.json"
        assert (await watch_once(service, HIRING, other)).baseline
        monkeypatch.undo()
        assert (await watch_once(service, HIRING, other)).baseline_partial


async def test_x7_a_session_keeps_its_history_when_a_refresh_fails(settings, tmp_path) -> None:
    publisher = Publisher(board((1, "Driver"), (2, "Clerk")))
    store = SessionStore(tmp_path)
    fresh = HIRING.model_copy(update={"fresh": True})
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        first, problem = await store.collect(local._service, HIRING, 1)
        assert first and problem is None
        read_at = first.pages[0].sources[0].provenance.fetched_at

        publisher.says(503)
        none, failed = await store.collect(local._service, fresh, 1, prior=first, refresh=True)
        assert none is None and failed and failed.status == "failed"
        assert len([*tmp_path.iterdir()]) == 1, "A failed read saves nothing"
        held = await store.load(first.id)
        assert held.pages[0].sources[0].provenance.fetched_at == read_at

        publisher.reply = board((1, "Driver"))
        second, _ = await store.collect(local._service, fresh, 1, prior=first, refresh=True)
        assert second and second.baseline == first.id
        changes = second.changes_since(await store.load(first.id))
        assert len(changes.removed) == 1 and changes.unchanged == 1
        assert second.pages[0].sources[0].provenance.fetched_at > read_at


async def test_x7_a_session_does_not_call_an_unread_row_removed(settings, tmp_path) -> None:
    """A refresh in which one read failed has rows, but it cannot prove that others are gone."""
    publisher = Publisher(board((1, "Driver"), (2, "Clerk")))
    store = SessionStore(tmp_path)
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        first, _ = await store.collect(local._service, HIRING, 1)
        publisher.reply = board((1, "Driver"))
        fresh = HIRING.model_copy(update={"fresh": True})
        second, _ = await store.collect(local._service, fresh, 1, prior=first, refresh=True)
    assert first and second and len(second.changes_since(first).removed) == 1
    second.pages[0].sources[0].provenance.failed_reads = 1
    changes = second.changes_since(first)
    assert not changes.removed and len(changes.unobserved) == 1 and changes.unchanged == 1


async def test_x7_an_attached_page_keeps_every_time_it_was_seen(settings, tmp_path) -> None:
    """A later look at a page is added beside the earlier one. A failed refresh changes neither."""
    store = SessionStore(tmp_path)
    objective = Objective(kind="position", role="Driver", fields=["title"])
    seen = [
        WebObservation(
            url="https://example.org/jobs", observed_at=f"2026-12-{day}T10:00:00Z", excerpt=text
        )
        for day, text in ((20, "Driver wanted"), (21, "Driver wanted"), (22, "No open jobs"))
    ]
    session = await store.checkpoint(objective)
    for observation in (*seen, seen[0]):
        session = await store.checkpoint(objective, session, observation)
    assert session.observations == seen, "The same capture twice is one observation"
    publisher = Publisher()
    publisher.says(503)
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        none, failed = await store.collect(local._service, HIRING, 1, prior=session, refresh=True)
    assert none is None and failed and failed.status == "failed"
    assert (await store.load(session.id)).observations == seen


# Old callers


def test_an_earlier_reader_ignores_the_new_fields() -> None:
    """The response only grew. Dropping the new fields gives the earlier response."""
    answer = ExecuteResponse(
        provider="example-source",
        capability="rows.list",
        data={"rows": []},
        provenance={
            "source_urls": [],
            "fetched_at": "2026-12-27T00:00:00Z",
            "upstream_status": 200,
        },
    ).model_dump(mode="json")
    provenance = answer["provenance"]
    added = {"oldest_read_at": None, "failed_reads": 0}
    assert {name: provenance.pop(name) for name in added} == added and not answer.pop("partial")
    assert set(answer) == {
        "success",
        "provider",
        "capability",
        "data",
        "primitives",
        "provenance",
        "page",
    }
    earlier = ExecuteResponse.model_validate(answer)
    assert not earlier.partial and earlier.provenance.failed_reads == 0


def test_not_found_is_no_outage() -> None:
    assert (ResourceNotFound.code, ResourceNotFound.retryable) == ("not_found", False)


def test_x5_a_first_try_that_another_way_replaces_leaves_no_failed_read() -> None:
    with count_reads() as reads:
        with pytest.raises(UpstreamError), replaceable():
            note_unread()
            raise UpstreamError("The old address is down")
        assert reads.failed == 0
        with replaceable():
            note_unread()
        assert reads.failed == 1


# X5. An answer that another address gives whole


def portal(platform: str) -> Portal:
    return Portal(
        base=f"https://{platform}.example.org",
        name="Example portal",
        country="US",
        sample="abcd-1234",
        platform=platform,  # type: ignore[arg-type]
    )


def two_ways(status: int, page: str | None, *found: dict[str, Any]) -> Publisher:
    """Portals whose first address refuses and whose second gives the whole answer."""

    def reply(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/api/v3/views/" in path:
            return httpx.Response(200, json=list(found))
        if path.endswith("/package_show"):
            tables = [{"id": "table-1", "datastore_active": True}]
            package = {"id": "abcd-1234", "title": "Example", "resources": tables}
            return httpx.Response(200, json={"success": True, "result": package})
        if path.endswith("/datastore_search"):
            result = {"fields": [{"id": "size"}], "records": list(found), "total": len(found)}
            return httpx.Response(200, json={"success": True, "result": result})
        return httpx.Response(status, text=page) if page else httpx.Response(status, json={})

    return Publisher(reply)


@pytest.mark.parametrize("found", [[], [{"_id": 1, "size": "12"}]])
@pytest.mark.parametrize(
    ("kind", "status", "page"),
    [
        ("socrata", 429, None),
        ("portal-socrata", 429, "<h1>Slow down</h1>"),
        ("portal-ckan", 500, None),
        ("portal-ckan", 403, "<h1>Not allowed</h1>"),
        ("portal-ckan-groups", 500, None),
    ],
)
async def test_x5_an_answer_that_another_address_gives_whole_is_whole_and_kept(
    settings: Settings,
    cache: CacheStore,
    kind: str,
    status: int,
    page: str | None,
    found: list[dict[str, Any]],
) -> None:
    publisher = two_ways(status, page, *found)
    http = http_for(settings, publisher)
    adapter: SourceAdapter
    options: dict[str, Any] = {"dataset_id": "abcd-1234", "limit": 5}
    if kind == "socrata":
        here = settings.model_copy(
            update={
                "socrata_sites": {"example": "https://data.example.org"},
                "socrata_app_token": "synthetic",
            }
        )
        adapter = SocrataAdapter(here, http)
        options["site"] = "example"
    else:
        platform = kind.split("-")[1]
        adapter = PortalAdapter(http, portal(platform), socrata_app_token="synthetic")
        if platform == "ckan":
            options["filters"] = [{"column": "size", "op": "gte", "value": "10"}]
        if kind.endswith("groups"):
            options["group_by"] = ["size"]
    gateway = gateway_for(settings, http, cache, adapter)
    call = ExecuteRequest(provider=adapter.provider_id, capability="records.query", options=options)
    first = await gateway.execute_coalesced(call, request_id="x5")
    assert first.data["count"] == len(found) and publisher.count() > 1
    assert first.provenance.failed_reads == 0 and not first.partial
    again = await gateway.execute_coalesced(call, request_id="x5")
    assert again.provenance.cache_hit and again.data == first.data and publisher.count() == 0
    evidence = await Research(gateway._registry, gateway, 20).read(
        RecordsRequest(calls=[RecordCall(**call.model_dump(exclude={"cache_ttl_seconds"}))]), "x5"
    )
    assert evidence.sources[0].status == ("ok" if found else "empty")
    assert "could not be read" not in (evidence.sources[0].limitations or "")
    await http.close()


async def test_x5_a_guessed_address_that_fails_does_not_mark_the_answer(settings: Settings) -> None:
    """Most companies have no trust host, and one of the usual addresses holds the list."""
    listed = "<h1>Subprocessors</h1><p>Example Hosting GmbH hosts our service.</p>"
    replies = {"/subprocessors": httpx.Response(503)}

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.host == "trust.example.com":
            raise httpx.ConnectError("no such host") from socket.gaierror()
        return replies.get(request.url.path, httpx.Response(404))

    http = http_for(settings, Publisher(reply))
    gateway = gateway_for(settings, http, MemoryCache(), TrustCenterAdapter(http))
    call = ExecuteRequest(
        provider="trust-center",
        capability="subprocessors.inspect",
        options={"domain": "example.com"},
    )
    with pytest.raises(UpstreamError, match="not evidence"):
        await gateway.execute(call, request_id="x5")
    replies["/legal/subprocessors"] = httpx.Response(200, html=listed)
    found = await gateway.execute(call, request_id="x5")
    assert found.data["found_page"] and not found.partial and not found.provenance.failed_reads
    await http.close()

    # A name that does not exist is a no.
    async def unknown(host: str) -> None:
        if host.startswith("trust."):
            raise UpstreamError(f"Could not resolve upstream host: {host}") from socket.gaierror()

    http = http_for(settings, Publisher(lambda request: httpx.Response(404)))
    http._check_dns = unknown  # type: ignore[method-assign]
    gateway = gateway_for(settings, http, MemoryCache(), TrustCenterAdapter(http))
    none = await gateway.execute(call, request_id="x5")
    assert none.data["found_page"] is False
    assert not none.partial and not none.provenance.failed_reads
    await http.close()


async def test_x5_a_failed_read_makes_the_answer_partial(settings: Settings) -> None:
    """An adapter can miss a part without saying so. Both marks then agree."""
    publisher = Publisher()
    http = http_for(settings, publisher)

    async def answer() -> AdapterResult:
        await http.get("https://example.org/total", allowed_hosts=("example.org",))
        return rows()

    gateway = gateway_for(settings, http, MemoryCache(), Source(answer))
    publisher.says(503)
    holed = await gateway.execute(ROWS, request_id="x5")
    assert holed.partial and holed.provenance.failed_reads == 1
    publisher.says(200)
    whole = await gateway.execute(ROWS, request_id="x5")
    assert not whole.partial and not whole.provenance.failed_reads
    # A record or a page that the publisher does not have is an answer.
    publisher.says(404)
    call = ROWS.model_copy(update={"cache_ttl_seconds": 0})
    assert not (await gateway.execute(call, request_id="x5")).partial
    await http.close()


async def test_x5_both_addresses_down_is_still_a_failure(settings: Settings) -> None:
    publisher = Publisher()
    publisher.says(429, json={})
    http = http_for(settings, publisher)
    adapter = PortalAdapter(http, portal("socrata"), socrata_app_token="synthetic")
    call = ExecuteRequest(
        provider=adapter.provider_id,
        capability="records.query",
        options={"dataset_id": "abcd-1234"},
    )
    with pytest.raises(UpstreamRateLimited):
        await gateway_for(settings, http, MemoryCache(), adapter).execute(call, request_id="x5")
    assert publisher.count() == 5
    await http.close()


async def test_x5_every_way_to_send_a_request_counts_its_answer(settings: Settings) -> None:
    """An adapter that sends one request by itself still read its publisher now."""
    publisher = Publisher()
    http = http_for(settings, publisher)
    at: dict[str, Any] = {"allowed_hosts": ("example.org",)}
    with count_reads() as reads:
        await http._request_once(
            "GET",
            "https://example.org/a",
            params=None,
            headers=None,
            json_body=None,
            form_body=None,
            **at,
        )
        assert (reads.answered, reads.failed) == (1, 0)
        await http.get("https://example.org/a", **at)
        assert (reads.answered, reads.failed) == (2, 0)
        # A redirect is no answer yet. What it leads to is one.
        publisher.reply = lambda request: (
            httpx.Response(302, headers={"Location": "/b"}) if request.url.path == "/a" else works()
        )
        await http.get("https://example.org/a", **at)
        assert (reads.answered, reads.failed) == (3, 0)
        # The reason on an error page is not one more read, whatever its format.
        publisher.says(403, html="<h1>Refused</h1>")
        refused = await http.get("https://example.org/a", **at)
        with pytest.raises(UpstreamError):
            refused.json()
        assert (reads.answered, reads.failed) == (3, 0)
        # A page in place of data was sent, but it answered nothing.
        publisher.says(200, html="<h1>Blocked</h1>")
        blocked = await http.get("https://example.org/a", **at)
        with pytest.raises(UpstreamError):
            blocked.json()
        assert (reads.answered, reads.failed) == (3, 1)
    await http.close()


async def test_x5_a_partial_answer_always_counts_a_failed_read(settings: Settings) -> None:
    """Watches and sessions look at this count, so an adapter that only says partial is seen."""
    http = http_for(settings, Publisher())
    gateway = gateway_for(settings, http, MemoryCache(), Source(lambda: rows(partial=True)))
    answer = await gateway.execute(ROWS, request_id="x5")
    assert answer.partial and answer.provenance.failed_reads == 1
    await http.close()


# X5 and X7. Files that an adapter holds in memory


class Clock:
    """One clock for the modules that hold files. A test moves it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *modules: Any) -> None:
        self.start, self.passed = datetime(2026, 12, 27, tzinfo=UTC), 0.0
        clock = self

        class Date(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return clock.start + timedelta(seconds=clock.passed)

        class Seconds:
            monotonic = staticmethod(lambda: 1_000.0 + clock.passed)

        for module in modules:
            monkeypatch.setattr(module, "datetime", Date)
            if hasattr(module, "time"):
                monkeypatch.setattr(module, "time", Seconds)

    def hours(self, hours: float) -> datetime:
        return self.start + timedelta(hours=hours)


async def test_x5_a_held_build_with_a_hole_is_kept_for_a_short_time_and_marked(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One small file that is down must not send every question for all the good files again."""
    clock = Clock(monkeypatch, bulk_files, gateway_module)
    down = True
    publisher = Publisher(
        lambda request: httpx.Response(500 if down and request.url.path == "/b" else 200, json=[1])
    )
    http = http_for(settings, publisher)
    memory = Memory()

    async def build() -> list[int]:
        at = [f"https://example.org/{name}" for name in ("a", "b")]
        return [(await http.get(one, allowed_hosts=("example.org",))).status_code for one in at]

    async def answer() -> AdapterResult:
        assert await memory.remember("files", build)
        return rows()

    gateway = gateway_for(settings, http, MemoryCache(), Source(answer))
    together = await gateway.execute_batch(
        BatchExecuteRequest(calls=[ROWS, ROWS.model_copy(update={"cache_ttl_seconds": 0})]),
        request_id="x5",
    )
    assert publisher.count() == 5, "One good file and one that failed after its retries"
    clock.passed = 60
    later = await gateway.execute(ROWS, request_id="x5")
    assert publisher.count() == 0 and not later.provenance.cache_hit
    for response in (*(item.response for item in together.items), later):
        assert response and response.provenance.failed_reads == 1
    assert later.provenance.fetched_at == later.provenance.oldest_read_at == clock.hours(0)
    # The file is back. The next build is whole, and then the answer is kept.
    down, clock.passed = False, 301
    back = await gateway.execute(ROWS, request_id="x5")
    assert back.provenance.failed_reads == 0 and publisher.count() == 2
    assert (await gateway.execute(ROWS, request_id="x5")).provenance.cache_hit
    clock.passed = 3_000
    held = await gateway.execute(ROWS, request_id="x5")
    assert held.provenance.failed_reads == 0 and publisher.count() == 0
    await http.close()


async def test_x5_a_build_without_any_good_read_is_not_kept(settings: Settings) -> None:
    publisher = Publisher()
    publisher.says(503)
    http = http_for(settings, publisher)
    memory = Memory()

    async def build() -> int:
        got = await http.get("https://example.org/a", allowed_hosts=("example.org",))
        return got.status_code

    assert await memory.remember("file", build) == 503 and publisher.count() == 4
    publisher.says(200)
    assert await memory.remember("file", build) == 200 and publisher.count() == 1
    await http.close()


async def test_x7_a_table_made_from_a_held_file_is_as_old_as_the_file(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(monkeypatch, bulk_files)
    http = http_for(settings, Publisher(lambda request: httpx.Response(200, json=[1])))
    files, tables = Memory(), Memory()

    async def file() -> Any:
        return (await http.get("https://example.org/a", allowed_hosts=("example.org",))).json()

    async def table() -> Any:
        return await files.remember("file", file)

    await files.remember("file", file)
    clock.passed = 20 * 3_600
    await tables.remember("table", table)
    clock.passed = 22 * 3_600
    with count_reads() as reads:
        await tables.remember("table", table)
    assert (reads.held_since, reads.answered) == (clock.hours(0), 0)
    await http.close()


async def test_x7_a_csv_snapshot_keeps_the_time_of_its_real_read(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(monkeypatch, snapshots, gateway_module)
    snapshots.clear_snapshot_cache()
    publisher = Publisher(lambda request: httpx.Response(200, text="name\nExample\n"))
    http = http_for(settings, publisher)

    async def answer() -> AdapterResult:
        await snapshots.load_csv_snapshot(
            http,
            provider="example-source",
            url="https://example.org/list.csv",
            allowed_hosts=("example.org",),
        )
        return rows()

    gateway = gateway_for(settings, http, MemoryCache(), Source(answer))
    fresh = ROWS.model_copy(update={"cache_ttl_seconds": 0})
    first = await gateway.execute(fresh, request_id="x7")
    assert first.provenance.fetched_at == clock.hours(0) and not first.provenance.oldest_read_at
    publisher.says(503)
    clock.passed = 5 * 3_600
    later = await gateway.execute(fresh, request_id="x7")
    assert later.provenance.fetched_at == later.provenance.oldest_read_at == clock.hours(0)
    assert publisher.count() == 1
    snapshots.clear_snapshot_cache()
    await http.close()


async def test_x7_an_answer_without_a_read_never_says_read_now(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An adapter can hold data without saying so. The last read of its source is the newest time
    that its answer can have. A list of our own has no such read and keeps the time of the answer.
    """
    clock = Clock(monkeypatch, gateway_module)
    publisher = Publisher()
    http = http_for(settings, publisher)
    held: list[int] = []

    async def answer() -> AdapterResult:
        if not held:
            got = await http.get("https://example.org/a", allowed_hosts=("example.org",))
            held.append(got.status_code)
        return rows()

    source = Source(rows)
    gateway = gateway_for(settings, http, MemoryCache(), source)
    fresh = ROWS.model_copy(update={"cache_ttl_seconds": 0})
    clock.passed = 3_600
    ours = await gateway.execute(fresh, request_id="x7")
    assert ours.provenance.fetched_at == clock.hours(1)
    source.answer, clock.passed = answer, 2 * 3_600
    read = await gateway.execute(fresh, request_id="x7")
    assert read.provenance.fetched_at == clock.hours(2) and publisher.count() == 1
    clock.passed = 23 * 3_600
    kept = await gateway.execute(fresh, request_id="x7")
    assert kept.provenance.fetched_at == clock.hours(2) and publisher.count() == 0
    assert kept.provenance.oldest_read_at is None, "Nobody said how old it is"
    await http.close()


@pytest.mark.parametrize("status", [404, 403, 410, 503, None])
@pytest.mark.parametrize("held", [False, True])
async def test_x7_an_answer_made_from_a_refusal_has_the_time_of_this_read(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, status: int | None, held: bool
) -> None:
    """No such record, refused and did not answer are said now. An earlier read of the source for
    another question must not date them."""
    clock = Clock(monkeypatch, gateway_module)
    publisher = Publisher()
    http = http_for(settings, publisher)

    async def answer() -> AdapterResult:
        try:
            got = await http._request_once(
                "GET",
                "https://example.org/a",
                params=None,
                headers=None,
                json_body=None,
                form_body=None,
                allowed_hosts=("example.org",),
            )
        except httpx.HTTPError:
            got = None
        if held and not (got and got.status_code == 200):
            note_held(clock.hours(1))
        return rows(partial=got is None or got.status_code >= 500)

    gateway = gateway_for(settings, http, MemoryCache(), Source(answer))
    fresh = ROWS.model_copy(update={"cache_ttl_seconds": 0})
    clock.passed = 3_600
    assert (await gateway.execute(fresh, request_id="x7")).provenance.fetched_at == clock.hours(1)
    if status:
        publisher.says(status, text="no")
    else:
        publisher.times_out()
    clock.passed = 9 * 3_600
    told = (await gateway.execute(fresh, request_id="x7")).provenance
    # Data that was held, with a publisher that did not answer, stays as old as it is.
    unread = held and status not in (404, 403, 410)
    assert told.fetched_at == clock.hours(1 if unread else 9)
    assert told.oldest_read_at == (clock.hours(1) if held else None)
    await http.close()


async def test_x7_a_domain_that_the_registry_does_not_know_is_unknown_now(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(monkeypatch, gateway_module)

    def registry(request: httpx.Request) -> httpx.Response:
        name = request.url.path.rpartition("/")[2]
        if name == "held-example.com":
            return httpx.Response(200, json=record(name), headers=RDAP)
        return httpx.Response(404, json={"errorCode": 404}, headers=RDAP)

    http = http_for(settings, Publisher(registry))
    gateway = gateway_for(settings, http, MemoryCache(), DomainRegistrationAdapter(http))
    for hour, domain in enumerate(("held-example.com", "free-example.com")):
        clock.passed = hour * 3_600
        answer = await gateway.execute(
            ExecuteRequest(
                provider="domain-registration",
                capability="domains.get",
                options={"domain": domain},
            ),
            request_id="x7",
        )
        assert answer.data["registered"] == (hour == 0) and not answer.partial
        assert answer.provenance.fetched_at == clock.hours(hour)
    await http.close()


# X7. A fresh read that finds a record withdrawn


async def test_x7_an_older_answer_does_not_come_back_after_a_newer_one(
    settings: Settings, cache: CacheStore
) -> None:
    publisher = Publisher(lambda request: works(WORK))
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, cache)
    call = ExecuteRequest(**SEARCH)
    fresh = call.model_copy(update={"cache_ttl_seconds": 0})
    assert (await gateway.execute(call, request_id="x7")).primitives
    # A failed fresh read learns nothing, so the kept answer stays.
    publisher.says(503)
    with pytest.raises(UpstreamError):
        await gateway.execute(fresh, request_id="x7")
    assert (await gateway.execute(call, request_id="x7")).provenance.cache_hit
    publisher.reply = lambda request: works()
    assert not (await gateway.execute(fresh, request_id="x7")).primitives
    publisher.count()
    after = await gateway.execute(call, request_id="x7")
    assert not after.primitives and not after.provenance.cache_hit and publisher.count() == 1
    await http.close()


async def test_x7_a_fresh_read_in_a_wrong_shape_does_not_drop_the_kept_answer(
    settings: Settings, cache: CacheStore
) -> None:
    """A notice in place of data teaches nothing, so the good answer stays and recovery works."""
    publisher = Publisher(lambda request: works(WORK))
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, cache)
    call = ExecuteRequest(**SEARCH)
    await gateway.execute(call, request_id="x7")
    publisher.says(200, json={"message": "Service under maintenance"})
    with pytest.raises(UpstreamError):
        await gateway.execute(call.model_copy(update={"cache_ttl_seconds": 0}), request_id="x7")
    kept = await gateway.execute(call, request_id="x7")
    assert kept.primitives and kept.provenance.cache_hit
    await http.close()


@pytest.mark.parametrize("late", ["rows", "gone"])
@pytest.mark.parametrize("newer", ["kept", "fresh", "partial"])
async def test_x7_a_slow_older_read_does_not_undo_a_newer_one(
    settings: Settings, cache: CacheStore, late: str, newer: str
) -> None:
    http = http_for(settings, Publisher())
    go = asyncio.Event()
    source = Source(rows)
    gateway = gateway_for(settings, http, cache, source)

    async def slow() -> AdapterResult:
        await go.wait()
        if late == "gone":
            raise ResourceNotFound("No such record")
        return rows(cache_ttl_seconds=60)

    source.answer = slow
    older = asyncio.create_task(gateway.execute(ROWS, request_id="x7"))
    await settle()
    new = rows(partial=newer == "partial")
    new.data = {"rows": ["new"]}
    source.answer = lambda: new
    lifetime = 0 if newer == "fresh" else None
    await gateway.execute(ROWS.model_copy(update={"cache_ttl_seconds": lifetime}), request_id="x7")
    go.set()
    if late == "gone":
        with pytest.raises(ResourceNotFound):
            await older
    else:
        assert (await older).data == {"rows": [1]}, "The caller gets what its read brought"
    ran = source.runs
    after = await gateway.execute(ROWS, request_id="x7")
    if newer == "partial" and late == "rows":
        # An answer with a hole settled nothing, so the whole older one is kept.
        assert after.data == {"rows": [1]} and after.provenance.cache_hit
    else:
        assert after.data == {"rows": ["new"]}
        assert after.provenance.cache_hit == (newer == "kept") == (source.runs == ran)
    if late == "rows":  # An error that a test looks at holds on to its call.
        assert not gateway._turns, "An idle key leaves nothing behind"
    await http.close()


@pytest.mark.parametrize("failed", [0, 1])
async def test_x7_a_record_that_is_gone_is_not_served_again(
    settings: Settings, cache: CacheStore, failed: int
) -> None:
    source = Source(rows)
    http = http_for(settings, Publisher())
    gateway = gateway_for(settings, http, cache, source)
    await gateway.execute(ROWS, request_id="x7")

    def gone() -> AdapterResult:
        for _ in range(failed):
            note_unread()
        raise ResourceNotFound("No such record")

    source.answer = gone
    with pytest.raises(ResourceNotFound):
        await gateway.execute(ROWS.model_copy(update={"cache_ttl_seconds": 0}), request_id="x7")
    if failed:  # A read failed on the way, so this proves nothing.
        assert (await gateway.execute(ROWS, request_id="x7")).provenance.cache_hit
    else:
        with pytest.raises(ResourceNotFound):
            await gateway.execute(ROWS, request_id="x7")
    await http.close()


async def test_x7_a_fresh_read_works_while_the_cache_is_down(settings: Settings) -> None:
    class Down(MemoryCache):
        async def get(self, key: str) -> Any:
            raise CacheUnavailable("Redis cache read failed")

        async def set(self, key: str, value: Any, ttl_seconds: int) -> None:
            raise CacheUnavailable("Redis cache write failed")

    http = http_for(settings, Publisher())
    gateway = gateway_for(settings, http, Down(), Source(rows))
    fresh = ROWS.model_copy(update={"cache_ttl_seconds": 0})
    assert (await gateway.execute(fresh, request_id="x7")).data == {"rows": [1]}
    with pytest.raises(CacheUnavailable):
        await gateway.execute(ROWS, request_id="x7")
    await http.close()


# X5. A manifest source whose total and list disagree


@pytest.mark.parametrize("body", [{"items": [{"name": "a"}]}, {"objects": None}])
async def test_x5_a_total_without_its_list_is_no_empty_answer(settings, body) -> None:
    publisher = Publisher()
    http = http_for(settings, publisher)
    gateway = gateway_for(settings, http, MemoryCache(), manifest_adapter("npmjs", http))
    call = ExecuteRequest(
        provider="npmjs", capability="packages.search", options={"query": "example"}
    )
    publisher.says(200, json={**body, "total": 7})
    with pytest.raises(UpstreamError, match="not an empty result"):
        await gateway.execute(call, request_id="x5")
    # A page past the end has a total and an empty list. No match can have a null list.
    for reply in ({"objects": [], "total": 7}, {"objects": None, "total": 0}):
        publisher.says(200, json=reply)
        fresh = call.model_copy(update={"cache_ttl_seconds": 0})
        answer = await gateway.execute(fresh, request_id="x5")
        assert answer.page.total == reply["total"] and not answer.primitives
    await http.close()


# X7. A watch on a source with one part that stays down


async def test_x7_a_watch_reports_a_new_row_once_while_one_part_stays_down(
    settings: Settings, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = Publisher(board((1, "Driver"), (2, "Clerk")))
    state = tmp_path / "watch.json"
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        service = local._service

        async def look() -> WatchResult:
            return await watch_once(service, HIRING, state)

        first = await look()
        read = service.gateway.execute_coalesced
        hidden: tuple[str, ...] = ()

        async def with_a_hole(request: ExecuteRequest, *, request_id: str) -> ExecuteResponse:
            answer = await read(request, request_id=request_id)
            answer.provenance.failed_reads = 1
            for job in answer.primitives:
                for name in hidden:
                    setattr(job, name, None)
            return answer

        monkeypatch.setattr(service.gateway, "execute_coalesced", with_a_hole)
        # Row 2 and a field are not in the reply. Row 1 has a new title and row 3 is new.
        hidden = ("locations", "updated_at")
        publisher.reply = board((1, "Lead driver"), (3, "Cook"))
        seen = await look()
        assert [(row.change, row.reason) for row in seen.rows if row.change == "changed"] == [
            ("changed", ["title"])
        ], "A field that could not be read is not reported as gone"
        assert (len(seen.changes.added), len(seen.changes.changed)) == (1, 1)
        assert (len(seen.changes.unobserved), seen.changes.removed) == (1, [])
        assert seen.changes.unchanged == 0 and seen.failures and not seen.preserved
        assert seen.confirmed_at == first.confirmed_at

        for _ in range(2):
            same = await look()
            assert not same.rows and same.preserved and same.baseline_partial
            assert (same.changes.unchanged, len(same.changes.unobserved)) == (2, 1)
            assert same.confirmed_at == first.confirmed_at

        monkeypatch.undo()
        whole = await look()
        assert not whole.failures and whole.confirmed_at > first.confirmed_at
        assert [row.change for row in whole.rows] == ["changed", "removed"]
        filled, gone = whole.rows
        assert filled.key == seen.changes.added[0], "Row 3 has its missing fields only now"
        assert all(field.old is None for field in filled.fields)
        assert gone.key == seen.changes.unobserved[0], "Only now is row 2 gone"
        assert not (await look()).baseline_partial


async def test_x7_a_watch_is_not_confirmed_while_one_of_its_sources_is_not_whole(
    settings: Settings, tmp_path
) -> None:
    """The change of a whole source is stored. The rows of the other are still as old as before."""
    recipe = parse_workflow_request(
        {
            "workflow": "monitor",
            "inputs": {
                "calls": [
                    SEARCH,
                    {
                        "provider": "public-procurement-bids",
                        "capability": "bids.search",
                        "options": {"notice_type": "solicitation", "limit": 5},
                    },
                ]
            },
        }
    )
    title, down = "Example work", False

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.crossref.org":
            return works({**WORK, "title": [title]})
        if request.url.host == LA and down:
            return httpx.Response(503)
        return httpx.Response(200, json=[BID] if request.url.host == NYC else [])

    state = tmp_path / "watch.json"
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(reply), resolve_dns=False
    ) as local:
        first = await watch_once(local._service, recipe, state)
        assert first.baseline and "confirmed_at" not in json.loads(state.read_text())
        title, down = "Example work, second edition", True
        seen = await watch_once(local._service, recipe, state)
        assert [row.reason for row in seen.rows] == [["title"]] and not seen.preserved
        assert seen.failures and seen.confirmed_at == first.confirmed_at
        again = await watch_once(local._service, recipe, state)
        assert not again.rows and again.confirmed_at == first.confirmed_at
        down = False
        whole = await watch_once(local._service, recipe, state)
        # Without a row to report, only the time moves.
        assert not whole.rows and whole.confirmed_at > first.confirmed_at
        assert (await watch_once(local._service, recipe, state)).confirmed_at > whole.confirmed_at


# X7. Five times that are never mixed


async def test_x7_five_times_each_have_a_field_and_do_not_mix(
    settings: Settings, cache: CacheStore, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(monkeypatch, gateway_module, watch_module)
    observed = datetime(2026, 6, 30, tzinfo=UTC)
    published = datetime(2026, 9, 1, tzinfo=UTC)
    held = clock.hours(-20)
    publisher = Publisher()
    publisher.says(200, json=[1])
    http = http_for(settings, publisher)

    async def answer() -> AdapterResult:
        reply = await http.get("https://example.org/rows", allowed_hosts=("example.org",))
        ensure_success(reply, provider="example-source")
        note_held(held)  # A file from an earlier read helped to answer.
        fact = Observation(
            id="example-source:1",
            provider="example-source",
            title="Trucks of Example Trucking Co",
            metric="trucks",
            value=28,
            observed_at=observed,
            published_at=published,
        )
        return rows(primitives=[fact])

    gateway = gateway_for(settings, http, cache, Source(answer))
    research = Research(gateway._registry, gateway, 10)

    def times(answer: ExecuteResponse) -> tuple[datetime | None, ...]:
        [fact] = answer.primitives
        assert isinstance(fact, Observation)
        source = answer.provenance
        return fact.observed_at, fact.published_at, source.fetched_at, source.oldest_read_at

    read = clock.start
    assert times(await gateway.execute(ROWS, request_id="x7")) == (observed, published, read, held)

    clock.passed = 30  # A hit moves no time.
    kept = await gateway.execute(ROWS, request_id="x7")
    assert kept.provenance.cache_hit and times(kept) == (observed, published, read, held)
    short = await research.read(RecordsRequest(calls=[RecordCall(**ROWS.model_dump())]), "x7")
    [source] = short.sources
    dates = {name: source.records[0].facts[name] for name in ("observed_at", "published_at")}
    assert dates == {"observed_at": "2026-06-30T00:00:00Z", "published_at": "2026-09-01T00:00:00Z"}
    assert source.provenance and source.provenance.fetched_at == read
    assert source.provenance.oldest_read_at == held

    recipe = parse_workflow_request(
        {"workflow": "monitor", "inputs": {"calls": [ROWS.model_dump(exclude_none=True)]}}
    )
    state = tmp_path / "watch.json"
    clock.passed = 40
    first = await watch_once(research, recipe, state)
    confirmed = clock.start + timedelta(seconds=40)
    assert (first.attempted_at, first.confirmed_at) == (confirmed, confirmed)

    # A failed read moves only the time of the attempt. What was confirmed can still be read.
    publisher.says(503)
    clock.passed = 50
    down = await watch_once(research, recipe, state)
    assert down.status == "failed" and down.preserved
    assert down.attempted_at == clock.start + timedelta(seconds=50)
    assert down.confirmed_at == confirmed
    report = WatchState.model_validate_json(state.read_text(encoding="utf-8")).report
    assert report.sources[0].provenance and report.sources[0].provenance.fetched_at == confirmed
    assert report.sources[0].provenance.oldest_read_at == held
    await http.close()


# X6. The order of pages from the general Socrata source


@pytest.mark.parametrize(
    ("select", "sent", "noted"),
    [
        (None, ":id", False),
        (":id,*", ":id", False),
        (":*, name", ":id", False),
        ("name, :updated_at", ":id", False),
        ("name, upper(city) as town", None, True),
        ("count(*) as total", None, True),
    ],
)
async def test_x6_pages_of_a_socrata_table_have_an_order_or_say_that_they_have_none(
    settings: Settings, select: str | None, sent: str | None, noted: bool
) -> None:
    here = settings.model_copy(
        update={"socrata_sites": {"example": "https://data.example.org"}, "socrata_app_token": None}
    )
    orders: list[str | None] = []

    def reply(request: httpx.Request) -> httpx.Response:
        orders.append(request.url.params.get("$order"))
        full = int(request.url.params["$offset"]) == 0
        return httpx.Response(200, json=[{"name": "Example"}] * (2 if full else 1))

    publisher = Publisher(reply)
    http = http_for(here, publisher)
    gateway = gateway_for(here, http, MemoryCache(), SocrataAdapter(here, http))
    options: dict[str, Any] = {"site": "example", "dataset_id": "abcd-1234", "limit": 2}
    if select:
        options["select"] = select

    async def ask(**more: Any) -> ExecuteResponse:
        return await gateway.execute(
            ExecuteRequest(
                provider="socrata", capability="records.query", options={**options, **more}
            ),
            request_id="x6",
        )

    answer = await ask()
    assert orders == [sent] and answer.page.next_cursor == "2"
    assert ("order" in answer.data.get("note", "")) is noted
    # The caller chose an order, or there is no other page to fit.
    assert "note" not in (await ask(order="name")).data
    assert "note" not in (await ask(offset=4)).data
    if select is None:  # A view without row IDs is read again without an order, and says so.
        publisher.reply = lambda request: (
            httpx.Response(400, json={"message": "No such column: :id"})
            if "$order" in request.url.params
            else reply(request)
        )
        view = await ask(dataset_id="view-1234")
        assert orders[-1] is None and "not fixed" in view.data["note"]
    await http.close()


# X3. A definition that the publisher states must not be cut without a word


@pytest.mark.parametrize("size", [1_900, 60_000])
async def test_x3_a_dataset_description_is_whole_or_says_that_it_is_cut(settings, size) -> None:
    text = "AAI means issued. " + "x" * (size - 50) + " REV means the license was revoked"
    size = len(text)
    view = {
        "id": "abcd-1234",
        "name": "Example licenses",
        "description": text,
        "columns": [
            {"fieldName": "status", "dataTypeName": "text", "description": "Codes: " + "y" * 900},
            {"fieldName": "city", "dataTypeName": "text", "description": "Town"},
        ],
    }
    publisher = Publisher(
        lambda request: httpx.Response(
            200, json=view if "/api/views/" in request.url.path else [{"total": "3"}]
        )
    )
    http = http_for(settings, publisher)
    adapter = PortalAdapter(http, portal("socrata"))
    answer = await gateway_for(settings, http, MemoryCache(), adapter).execute(
        ExecuteRequest(
            provider=adapter.provider_id,
            capability="datasets.describe",
            options={"dataset_id": "abcd-1234"},
        ),
        request_id="x3",
    )
    said = answer.data
    if size < 10_000:
        assert said["description"] == text and "description_length" not in said
    else:
        assert text.startswith(said["description"]) and len(said["description"]) >= 5_000
        assert said["description_length"] == size
    status, city = said["columns"]
    assert status["description_length"] == 907 and len(status["description"]) >= 200
    assert city == {"id": "city", "type": "text", "description": "Town"}
    await http.close()
