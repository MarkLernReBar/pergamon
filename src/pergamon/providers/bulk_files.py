"""Read large public files in bounded pieces and keep the parsed result in memory.

Publishers often post one large CSV or ZIP and no search API. ``snapshots.py`` suits a small
CSV that fits in one response. This module suits files larger than the response limit. It asks
for byte ranges, so no single response passes ``PERGAMON_MAX_RESPONSE_BYTES``, and it checks that
the publisher did not replace the file between two pieces.
"""

from __future__ import annotations

import asyncio
import ctypes
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar, cast

from pergamon.config import Settings
from pergamon.errors import UpstreamError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway, HttpResult, ensure_success

DEFAULT_TTL_SECONDS = 86_400.0
PIECE_BYTES = 20_000_000
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class FilePiece:
    """One piece of a file, in order. ``end`` equals ``total`` on the last piece."""

    content: bytes
    start: int
    total: int
    source_url: str
    modified: datetime | None

    @property
    def end(self) -> int:
        return self.start + len(self.content)


@dataclass(frozen=True, slots=True)
class BulkFile:
    content: bytes
    source_url: str
    fetched_at: datetime
    modified: datetime | None


def _modified(result: HttpResult) -> datetime | None:
    try:
        return parsedate_to_datetime(result.header("last-modified") or "")
    except (TypeError, ValueError):
        return None


def _version(result: HttpResult) -> str | None:
    return result.header("etag") or result.header("last-modified")


def free_memory() -> None:
    """Python on Linux keeps freed blocks. Unpacking leaves hundreds of MB, so hand them back."""
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError, TypeError):
        pass  # Only the C library on Linux has this call.


async def read_pieces(
    http: HttpGateway,
    settings: Settings,
    *,
    provider: str,
    url: str,
    allowed_hosts: tuple[str, ...],
    max_bytes: int,
    whole: bool = False,
    timeout_seconds: float = 120.0,
) -> AsyncIterator[FilePiece]:
    """Yield a file from the first byte on. Stop iterating to leave the rest unread.

    Set ``whole`` for a publisher that ignores ranges and always sends the entire file. Its reply
    may then reach ``max_bytes``. Otherwise the usual response limit applies to each piece.
    """
    size = min(PIECE_BYTES, settings.max_response_bytes)
    start = 0
    version: str | None = None
    while True:
        result = await http.get(
            url,
            allowed_hosts=allowed_hosts,
            # A compressed reply would make byte offsets meaningless.
            headers={"Range": f"bytes={start}-{start + size - 1}", "Accept-Encoding": "identity"},
            timeout_seconds=timeout_seconds,
            max_bytes=max_bytes if whole else None,
        )
        ensure_success(result, provider=provider)
        if start == 0:
            version = _version(result)
        elif _version(result) != version:
            raise UpstreamError(f"{provider} replaced its file during the read. Try again.")
        if result.status_code == 206:
            found = _CONTENT_RANGE.fullmatch(result.header("content-range") or "")
            if found is None or int(found[1]) != start or not result.content:
                raise UpstreamError(f"{provider} returned a different part of the file")
            total = int(found[3])
        elif start == 0:
            # The publisher ignored the range and sent the whole file.
            total = len(result.content)
        else:
            raise UpstreamError(f"{provider} stopped serving parts of the file")
        if total > max_bytes:
            raise UpstreamResponseTooLarge(
                f"{provider} file is {total:,} bytes. The limit here is {max_bytes:,}."
            )
        piece = FilePiece(result.content, start, total, result.url, _modified(result))
        yield piece
        start = piece.end
        if start >= total:
            return


async def read_file(
    http: HttpGateway,
    settings: Settings,
    *,
    provider: str,
    url: str,
    allowed_hosts: tuple[str, ...],
    max_bytes: int,
    whole: bool = False,
    timeout_seconds: float = 120.0,
) -> BulkFile:
    """Read one whole file. Parse it in a thread, then keep the result with ``remember``."""
    pieces = [
        piece
        async for piece in read_pieces(
            http,
            settings,
            provider=provider,
            url=url,
            allowed_hosts=allowed_hosts,
            max_bytes=max_bytes,
            whole=whole,
            timeout_seconds=timeout_seconds,
        )
    ]
    return BulkFile(
        content=b"".join(piece.content for piece in pieces),
        source_url=pieces[0].source_url,
        fetched_at=datetime.now(UTC),
        modified=pieces[0].modified,
    )


class Memory:
    """Keep parsed files for one adapter. Callers that arrive together share one read."""

    def __init__(self, ttl_seconds: float = DEFAULT_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._kept: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def remember(self, key: str, build: Callable[[], Awaitable[T]]) -> T:
        """Return the kept value for ``key``, or build it once. A failure is not kept."""
        async with self._locks.setdefault(key, asyncio.Lock()):
            kept = self._kept.get(key)
            if kept is not None and kept[0] > time.monotonic():
                return cast(T, kept[1])
            value = await build()
            self._kept[key] = (time.monotonic() + self._ttl, value)
            return value
