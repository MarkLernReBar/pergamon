from __future__ import annotations

import json
import time
from typing import Protocol, cast, runtime_checkable

from pydantic import JsonValue
from redis.asyncio import Redis
from redis.exceptions import ResponseError, WatchError

from pergamon.config import Settings
from pergamon.errors import CacheUnavailable

# How long the start of the newest read is remembered. The longest limit of a read is 10 minutes
# (``slow_search_wait_seconds``). Not much longer, because after a step back of the server's clock
# the mark holds up newer reads.
_MARK_SECONDS = 900


class CacheStore(Protocol):
    async def get(self, key: str) -> JsonValue | None: ...

    async def set(self, key: str, value: JsonValue, ttl_seconds: int) -> None: ...

    async def close(self) -> None: ...


@runtime_checkable
class SharedCache(CacheStore, Protocol):
    """A store that several processes write to. It can tell which of their reads began later."""

    async def clock(self) -> int | None:
        """A time that all processes share, or None when the store cannot tell it now."""
        ...

    async def settle(
        self, key: str, value: JsonValue | None, ttl_seconds: int, *, began: int
    ) -> None:
        """Keep the value, or drop the kept one for None. Do neither if a read that began later
        has already settled this key."""
        ...


class MemoryCache:
    def __init__(self, *, max_entries: int = 10_000) -> None:
        self._max_entries = max_entries
        # Text, as in Redis. A caller that changes what it got cannot change the kept answer.
        self._values: dict[str, tuple[float, str]] = {}

    async def get(self, key: str) -> JsonValue | None:
        item = self._values.get(key)
        if item is None:
            return None
        expires_at, value = item
        if expires_at <= time.monotonic():
            self._values.pop(key, None)
            return None
        return cast(JsonValue, json.loads(value))

    async def set(self, key: str, value: JsonValue, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            return
        if len(self._values) >= self._max_entries:
            now = time.monotonic()
            expired = [key for key, (expires_at, _) in self._values.items() if expires_at <= now]
            for expired_key in expired:
                self._values.pop(expired_key, None)
            if len(self._values) >= self._max_entries:
                self._values.pop(next(iter(self._values)))
        kept = json.dumps(value, separators=(",", ":"))
        self._values[key] = (time.monotonic() + ttl_seconds, kept)

    async def close(self) -> None:
        self._values.clear()


class RedisCache:
    def __init__(self, url: str) -> None:
        self._redis: Redis = Redis.from_url(url, decode_responses=True)
        self._prefix = "pergamon:cache:"

    async def get(self, key: str) -> JsonValue | None:
        try:
            value = await self._redis.get(self._prefix + key)
        except Exception as exc:
            raise CacheUnavailable("Redis cache read failed") from exc
        if value is None:
            return None
        try:
            return cast(JsonValue, json.loads(value))
        except json.JSONDecodeError as exc:
            raise CacheUnavailable("Redis cache contains invalid JSON") from exc

    async def set(self, key: str, value: JsonValue, ttl_seconds: int) -> None:
        if ttl_seconds > 0:
            await self._write(self._prefix + key, value, ttl_seconds)

    async def clock(self) -> int | None:
        """The clock of the server, in microseconds. The clocks of the processes can differ."""
        try:
            seconds, micros = await self._redis.time()
        except Exception:
            # Without it, the last write wins.
            return None
        return int(seconds) * 1_000_000 + int(micros)

    async def settle(
        self, key: str, value: JsonValue | None, ttl_seconds: int, *, began: int
    ) -> None:
        name = self._prefix + key
        # A key of its own, so that a kept answer looks as it always did. The braces keep both keys
        # on one node of a cluster.
        mark = f"{self._prefix}began:{{{name}}}"
        try:
            async with self._redis.pipeline() as pipe:
                while True:
                    await pipe.watch(mark)
                    latest = await pipe.get(mark)
                    if latest is not None and int(latest) > began:
                        return
                    pipe.multi()  # type: ignore[no-untyped-call]
                    if value is None or ttl_seconds <= 0:
                        pipe.delete(name)
                    else:
                        pipe.set(name, json.dumps(value, separators=(",", ":")), ex=ttl_seconds)
                    pipe.set(mark, began, ex=_MARK_SECONDS)
                    try:
                        await pipe.execute()
                    except WatchError:
                        continue  # Another process settled this key just now.
                    return
        except ResponseError:
            # This user may not run all of these commands. As without a clock, the last write wins.
            await self._write(name, value, ttl_seconds)
        except Exception as exc:
            raise CacheUnavailable("Redis cache write failed") from exc

    async def _write(self, name: str, value: JsonValue | None, ttl_seconds: int) -> None:
        try:
            if value is None or ttl_seconds <= 0:
                await self._redis.delete(name)
            else:
                kept = json.dumps(value, separators=(",", ":"))
                await self._redis.set(name, kept, ex=ttl_seconds)
        except Exception as exc:
            raise CacheUnavailable("Redis cache write failed") from exc

    async def close(self) -> None:
        await self._redis.aclose()


def build_cache(settings: Settings) -> CacheStore:
    if settings.redis_url:
        return RedisCache(settings.redis_url)
    return MemoryCache()
