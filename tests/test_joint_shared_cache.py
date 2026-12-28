"""X7 across processes: a slow older read never undoes what a newer one settled.

Two gateways with their own state share one store, as two servers share one Redis. A publisher
changes its record while the first of them is still reading.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from redis.exceptions import NoPermissionError
from test_joint_reliability import (
    ROWS,
    FakePipeline,
    FakeRedis,
    Publisher,
    Source,
    gateway_for,
    http_for,
    redis_cache,
)

from pergamon.cache import CacheStore, MemoryCache, RedisCache, SharedCache
from pergamon.config import Settings
from pergamon.contracts import AdapterResult
from pergamon.errors import CacheUnavailable, ResourceNotFound
from pergamon.gateway import Gateway

FRESH = ROWS.model_copy(update={"cache_ttl_seconds": 0})


def answer(row: Any, **more: Any) -> AdapterResult:
    return AdapterResult(data={"rows": [row]}, source_urls=["https://example.org/rows"], **more)


class Server:
    """One process. Its source answers what ``says`` holds, after ``go`` is set."""

    def __init__(self, settings: Settings, cache: CacheStore) -> None:
        self.http = http_for(settings, Publisher())
        self.go = asyncio.Event()
        self.go.set()
        self.reading = asyncio.Event()
        self.says: Any = answer("old")
        self.source = Source(self._reply)
        self.gateway: Gateway = gateway_for(settings, self.http, cache, self.source)

    async def _reply(self) -> AdapterResult:
        said = self.says
        self.reading.set()
        await self.go.wait()
        if isinstance(said, Exception):
            raise said
        return said

    async def read(self, request: Any = ROWS) -> Any:
        return await self.gateway.execute_coalesced(request, request_id="x7")


@pytest.mark.parametrize("late", ["old", "gone"])
@pytest.mark.parametrize("newer", ["kept", "fresh", "gone", "partial"])
async def test_x7_a_slow_older_read_of_another_server_does_not_undo_a_newer_one(
    settings: Settings, late: str, newer: str
) -> None:
    store = FakeRedis()
    first, second = (Server(settings, redis_cache(store)) for _ in range(2))
    first.go.clear()
    first.says = answer("old") if late == "old" else ResourceNotFound("No such record")
    older = asyncio.create_task(first.read())
    await first.reading.wait()

    second.says = (
        ResourceNotFound("No such record")
        if newer == "gone"
        else answer("new", partial=newer == "partial")
    )
    request = ROWS.model_copy(update={"cache_ttl_seconds": None if newer == "kept" else 0})
    if newer == "gone":
        with pytest.raises(ResourceNotFound):
            await second.read(request)
    else:
        assert (await second.read(request)).data == {"rows": ["new"]}

    first.go.set()
    if late == "gone":
        with pytest.raises(ResourceNotFound):
            await older
    else:
        assert (await older).data == {"rows": ["old"]}, "The caller gets what its read brought"

    for server in (first, second):
        server.says = answer("now")
    seen = await second.read()
    if newer == "kept":
        assert seen.data == {"rows": ["new"]} and seen.provenance.cache_hit
    elif newer == "partial" and late == "old":
        # An answer with a hole settled nothing, so the whole older one is kept.
        assert seen.data == {"rows": ["old"]} and seen.provenance.cache_hit
    else:
        assert seen.data == {"rows": ["now"]} and not seen.provenance.cache_hit
    for server in (first, second):
        await server.http.close()


async def test_x7_two_servers_that_settle_at_once_leave_the_later_read(settings: Settings) -> None:
    """The write of each is watched, so neither can slip in after the other looked."""
    for order in ((1, 2), (2, 1)):
        store = FakeRedis()
        caches = {began: redis_cache(store) for began in order}
        await asyncio.gather(
            *(caches[began].settle("key", began, 60, began=began) for began in order)
        )
        assert await caches[1].get("key") == 2


async def test_x7_a_later_read_replaces_the_answer_of_an_earlier_version(
    settings: Settings,
) -> None:
    """An answer without a mark is read and replaced as before, and its shape did not change."""
    store = FakeRedis()
    server = Server(settings, redis_cache(store))
    await server.read()
    [name] = [key for key in store.values if ":began:" not in key]
    [mark] = store.values.keys() - {name}
    assert name in mark and store.ends[mark] == 900, "15 minutes, longer than any read may take"
    entry = json.loads(store.values[name])
    assert {key for key in entry if key.startswith("cache_")} == {
        "cache_stored_at",
        "cache_lifetime_seconds",
    }
    del store.values[mark]  # As an earlier version leaves it.
    assert (await server.read()).provenance.cache_hit
    server.says = answer("new")
    await server.read(FRESH)
    assert name not in store.values, "The forced read drops it"
    assert (await server.read()).data == {"rows": ["new"]}
    await server.http.close()


async def test_x7_a_store_that_cannot_tell_the_time_works_as_before(settings: Settings) -> None:
    class NoClock(FakeRedis):
        async def time(self) -> tuple[int, int]:
            raise ConnectionError("unknown command")

    store = NoClock()
    server = Server(settings, redis_cache(store))
    await server.read()
    assert (await server.read()).provenance.cache_hit and len(store.values) == 1
    await server.read(FRESH)
    server.says = answer("new")
    assert (await server.read()).data == {"rows": ["new"]}
    await server.http.close()


async def test_x7_a_settled_write_that_fails_is_named(settings: Settings) -> None:
    class ReadOnly(FakeRedis):
        def pipeline(self) -> Any:
            raise ConnectionError("read only")

    server = Server(settings, redis_cache(ReadOnly()))
    with pytest.raises(CacheUnavailable):
        await server.read()
    assert (await server.read(FRESH)).data == {"rows": ["old"]}, "It has nothing to keep"
    await server.http.close()


def test_only_a_store_of_several_processes_orders_their_reads() -> None:
    """The cache in memory belongs to one gateway, which orders its own reads."""
    assert isinstance(RedisCache("redis://unused"), SharedCache)
    assert not isinstance(MemoryCache(), SharedCache)


async def test_x7_a_redis_user_without_watch_still_keeps_and_drops_answers(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some servers allow only plain commands. The last write wins there, as in 0.5."""

    async def refuse(self: FakePipeline, key: str) -> None:
        raise NoPermissionError("this user has no permissions to run the 'watch' command")

    monkeypatch.setattr(FakePipeline, "watch", refuse)
    server = Server(settings, redis_cache())
    assert not (await server.read()).provenance.cache_hit
    assert (await server.read()).provenance.cache_hit
    server.says = answer("new")
    assert (await server.read(FRESH)).data == {"rows": ["new"]}
    assert (await server.read()).data == {"rows": ["new"]}, "The forced read dropped the old one"
    await server.http.close()


async def test_x7_a_redis_that_refuses_plain_writes_too_is_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refuse(*given: Any, **more: Any) -> None:
        raise NoPermissionError("not allowed")

    monkeypatch.setattr(FakePipeline, "watch", refuse)
    monkeypatch.setattr(FakeRedis, "set", refuse)
    with pytest.raises(CacheUnavailable):
        await redis_cache().settle("key", 1, 60, began=1)


async def test_x7_a_clock_that_steps_back_holds_up_newer_reads_only_while_the_mark_lives() -> None:
    store = FakeRedis()
    cache = redis_cache(store)
    await cache.settle("key", "before", 3600, began=2_000)
    await cache.settle("key", "after", 3600, began=1_000)
    assert await cache.get("key") == "before"
    [mark] = [key for key in store.values if ":began:" in key]
    assert store.ends[mark] <= 15 * 60
    await store.delete(mark)
    await cache.settle("key", "after", 3600, began=1_000)
    assert await cache.get("key") == "after"
