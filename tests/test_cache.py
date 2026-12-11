from __future__ import annotations

from pergamon.cache import MemoryCache, RedisCache


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def set(self, key: str, value: str, ex: int) -> None:
        self.values[key] = value

    async def aclose(self) -> None:
        return None


async def test_memory_cache_round_trip() -> None:
    cache = MemoryCache()
    await cache.set("key", {"ok": True}, 60)
    assert await cache.get("key") == {"ok": True}
    assert await cache.get("missing") is None


async def test_memory_cache_zero_ttl_does_not_store() -> None:
    cache = MemoryCache()
    await cache.set("key", {"ok": True}, 0)
    assert await cache.get("key") is None


async def test_redis_cache_round_trip() -> None:
    cache = RedisCache("redis://unused")
    fake = FakeRedis()
    cache._redis = fake  # type: ignore[assignment]
    await cache.set("key", {"ok": True}, 60)
    assert await cache.get("key") == {"ok": True}
    assert await cache.get("missing") is None
