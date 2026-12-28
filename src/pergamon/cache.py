from __future__ import annotations

import json
import time
from typing import Protocol, cast

from pydantic import JsonValue
from redis.asyncio import Redis

from pergamon.config import Settings
from pergamon.errors import CacheUnavailable


class CacheStore(Protocol):
    async def get(self, key: str) -> JsonValue | None: ...

    async def set(self, key: str, value: JsonValue, ttl_seconds: int) -> None: ...

    async def close(self) -> None: ...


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
        if ttl_seconds <= 0:
            return
        try:
            await self._redis.set(
                self._prefix + key,
                json.dumps(value, separators=(",", ":")),
                ex=ttl_seconds,
            )
        except Exception as exc:
            raise CacheUnavailable("Redis cache write failed") from exc

    async def close(self) -> None:
        await self._redis.aclose()


def build_cache(settings: Settings) -> CacheStore:
    if settings.redis_url:
        return RedisCache(settings.redis_url)
    return MemoryCache()
