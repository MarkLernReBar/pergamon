from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path

import httpx
import pytest

from pergamon.errors import UpstreamError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway
from pergamon.providers.bulk_files import DiskCache, Memory, read_file, read_pieces

URL = "https://files.example.org/big.csv"
BODY = bytes(range(256)) * 1000


def _serve(seen: list[str], *, versions: list[str] | None = None, ranges: bool = True):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        wanted = request.headers["range"]
        seen.append(wanted)
        etag = versions[len(seen) - 1] if versions else "v1"
        headers = {"ETag": etag, "Last-Modified": "Thu, 24 Dec 2026 04:30:21 GMT"}
        if not ranges:
            return httpx.Response(200, content=BODY, headers=headers)
        found = re.fullmatch(r"bytes=(\d+)-(\d+)", wanted)
        assert found
        start = int(found[1])
        part = BODY[start : int(found[2]) + 1]
        headers["Content-Range"] = f"bytes {start}-{start + len(part) - 1}/{len(BODY)}"
        return httpx.Response(206, content=part, headers=headers)

    return handler


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def _options(max_bytes: int = 10_000_000) -> dict:
    return {
        "provider": "example",
        "url": URL,
        "allowed_hosts": ("files.example.org",),
        "max_bytes": max_bytes,
    }


async def test_a_file_over_the_response_limit_arrives_whole(settings) -> None:
    settings = settings.model_copy(update={"max_response_bytes": 100_000})
    seen: list[str] = []
    found = await read_file(_gateway(settings, _serve(seen)), settings, **_options())

    assert found.content == BODY
    assert found.source_url == URL
    assert found.modified is not None and found.modified.year == 2026
    assert seen == ["bytes=0-99999", "bytes=100000-199999", "bytes=200000-299999"]


async def test_two_servers_may_stamp_one_file_apart(settings) -> None:
    settings = settings.model_copy(update={"max_response_bytes": 200_000})

    def serve(second: str):
        inner = _serve([], versions=["a", "b"])

        def handler(request: httpx.Request) -> httpx.Response:
            reply = inner(request)
            if reply.headers["etag"] == "b":
                reply.headers["last-modified"] = f"Thu, 24 Dec 2026 {second} GMT"
            return reply

        return _gateway(settings, handler)

    found = await read_file(serve("04:30:47"), settings, **_options(), mirror_seconds=600)
    assert found.content == BODY
    for stamp, allowed in (("04:30:47", 0), ("05:30:47", 600)):
        with pytest.raises(UpstreamError, match="replaced its file"):
            await read_file(serve(stamp), settings, **_options(), mirror_seconds=allowed)


async def test_a_caller_can_stop_early(settings) -> None:
    settings = settings.model_copy(update={"max_response_bytes": 100_000})
    seen: list[str] = []
    async for piece in read_pieces(_gateway(settings, _serve(seen)), settings, **_options()):
        assert piece.total == len(BODY) and piece.end == 100_000
        break
    assert len(seen) == 1


async def test_a_publisher_that_ignores_ranges_still_works(settings) -> None:
    seen: list[str] = []
    found = await read_file(_gateway(settings, _serve(seen, ranges=False)), settings, **_options())
    assert found.content == BODY and len(seen) == 1


async def test_ignored_ranges_use_the_limit_of_the_file(settings) -> None:
    settings.max_response_bytes = 64_000
    gateway = _gateway(settings, _serve([], ranges=False))
    assert (await read_file(gateway, settings, whole=True, **_options())).content == BODY
    with pytest.raises(UpstreamResponseTooLarge):
        await read_file(gateway, settings, whole=True, **_options(max_bytes=len(BODY) - 1))
    with pytest.raises(UpstreamResponseTooLarge):
        await read_file(gateway, settings, **_options())
    with pytest.raises(UpstreamResponseTooLarge):
        await gateway.get(
            URL,
            allowed_hosts=("files.example.org",),
            headers={"Range": "bytes=0-9", "Accept-Encoding": "identity"},
        )


async def test_a_file_replaced_during_the_read_is_refused(settings) -> None:
    settings = settings.model_copy(update={"max_response_bytes": 100_000})
    http = _gateway(settings, _serve([], versions=["v1", "v2", "v2"]))
    with pytest.raises(UpstreamError, match="replaced its file"):
        await read_file(http, settings, **_options())


async def test_an_unexpectedly_large_file_is_refused_after_one_piece(settings) -> None:
    seen: list[str] = []
    settings = settings.model_copy(update={"max_response_bytes": 100_000})
    with pytest.raises(UpstreamResponseTooLarge):
        await read_file(_gateway(settings, _serve(seen)), settings, **_options(150_000))
    assert len(seen) == 1


async def test_memory_shares_one_read_and_forgets_failures() -> None:
    memory, calls = Memory(), 0

    async def build() -> int:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        if calls == 1:
            raise UpstreamError("down")
        return calls

    with pytest.raises(UpstreamError):
        await memory.remember("a", build)
    assert await asyncio.gather(*(memory.remember("a", build) for _ in range(3))) == [2, 2, 2]


async def test_memory_expires() -> None:
    memory, calls = Memory(ttl_seconds=0), 0

    async def build() -> int:
        nonlocal calls
        calls += 1
        return calls

    assert [await memory.remember("a", build) for _ in range(2)] == [1, 2]
    await memory.remember("b", build)
    assert list(memory._kept) == ["b"]


def test_copies_on_disk_last_for_some_days(tmp_path: Path) -> None:
    cache = DiskCache(tmp_path, "example", 30)
    assert cache.read(URL) is None
    cache.write(URL, BODY)
    assert DiskCache(tmp_path, "example", 30).read(URL) == BODY
    (kept,) = (tmp_path / "cache" / "example").iterdir()
    kept.write_bytes(b"damaged")
    assert cache.read(URL) is None
    old = time.time() - 31 * 86_400
    os.utime(kept, (old, old))
    DiskCache(tmp_path, "example", 30).write(f"{URL}?2", b"new")
    assert not kept.exists()
    nowhere = DiskCache(None, "example", 30)
    nowhere.write(URL, BODY)
    assert nowhere.read(URL) is None
