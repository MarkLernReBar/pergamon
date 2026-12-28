"""Read large public files in bounded pieces and keep the parsed result in memory.

Publishers often post one large CSV or ZIP and no search API. ``snapshots.py`` suits a small
CSV that fits in one response. This module suits files larger than the response limit. It asks
for byte ranges, so no single response passes ``PERGAMON_MAX_RESPONSE_BYTES``, and it checks that
the publisher did not replace the file between two pieces.
"""

from __future__ import annotations

import asyncio
import ctypes
import hashlib
import logging
import re
import struct
import time
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TypeVar, cast

from pergamon.config import Settings
from pergamon.errors import UpstreamError, UpstreamResponseTooLarge
from pergamon.http import (
    HttpGateway,
    HttpResult,
    Reads,
    count_reads,
    ensure_success,
    note_held,
    note_unread,
)

DEFAULT_TTL_SECONDS = 86_400.0
# How long a value with a missing part is kept before the publisher is asked for all of it again.
_HOLE_SECONDS = 300.0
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


def _same_copy(first: HttpResult, later: HttpResult, mirror_seconds: float) -> bool:
    """Whether two replies carry one file, also when two servers of the publisher sent them."""
    if _version(first) == _version(later):
        return True
    a, b = _modified(first), _modified(later)
    sizes = [
        found and found[3]
        for found in (
            _CONTENT_RANGE.fullmatch(reply.header("content-range") or "")
            for reply in (first, later)
        )
    ]
    return bool(
        mirror_seconds > 0
        and a
        and b
        and sizes[0]
        and sizes[0] == sizes[1]
        and abs((a - b).total_seconds()) <= mirror_seconds
    )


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
    mirror_seconds: float = 0.0,
) -> AsyncIterator[FilePiece]:
    """Yield a file from the first byte on. Stop iterating to leave the rest unread.

    Set ``whole`` for a publisher that ignores ranges and always sends the entire file. Its reply
    may then reach ``max_bytes``. Otherwise the usual response limit applies to each piece.

    Set ``mirror_seconds`` for a publisher with several servers that each stamp their own copy.
    Pieces of the same total size may then differ by that much in their last-modified time.
    """
    size = min(PIECE_BYTES, settings.max_response_bytes)
    start = 0
    first: HttpResult | None = None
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
        if first is None:
            first = replace(result, content=b"")
        elif not _same_copy(first, result, mirror_seconds):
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
    mirror_seconds: float = 0.0,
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
            mirror_seconds=mirror_seconds,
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
        self._read_at: dict[str, datetime] = {}
        self._holes: dict[str, Reads] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def remember(self, key: str, build: Callable[[], Awaitable[T]]) -> T:
        """Return the kept value for ``key``, or build it once. A failed build is not kept.

        A value that was built although one of its reads failed is kept for a few minutes only, so
        that one missing file does not send every caller for all the others again. Each answer
        made from it is marked as one with an unread part.
        """
        async with self._locks.setdefault(key, asyncio.Lock()):
            kept = self._kept.get(key)
            if kept is not None and kept[0] > time.monotonic():
                note_held(self._read_at[key])
                if key in self._holes:
                    note_unread(self._holes[key])
                return cast(T, kept[1])
            with count_reads() as reads:
                value = await build()
            if reads.failed and not reads.answered:
                return value  # Nothing good was read that a new try would ask for again.
            now = time.monotonic()
            # Keys can hold a day or a company, so old values must not pile up in a server.
            self._kept = {name: held for name, held in self._kept.items() if held[0] > now}
            ttl = min(self._ttl, _HOLE_SECONDS) if reads.failed else self._ttl
            self._kept[key] = (now + ttl, value)
            self._read_at = {name: at for name, at in self._read_at.items() if name in self._kept}
            # A value made from a file that was already held is as old as that file.
            self._read_at[key] = reads.held_since or datetime.now(UTC)
            self._holes = {name: hole for name, hole in self._holes.items() if name in self._kept}
            self._holes.pop(key, None)
            if reads.failed:
                self._holes[key] = reads
            return value


class DiskCache:
    """Packed copies of files that never change, such as those of one dated run.

    It does nothing without a folder. A copy goes when it is older than ``days``.
    """

    def __init__(self, store: Path | None, name: str, days: int) -> None:
        self._folder = store / "cache" / name if store else None
        self._days = days
        self._swept = False

    def _path(self, url: str) -> Path | None:
        name = hashlib.sha256(url.encode()).hexdigest()[:40]
        return self._folder / f"{name}.z" if self._folder else None

    def read(self, url: str) -> bytes | None:
        path = self._path(url)
        try:
            if path is None or not path.is_file():
                return None
            content = zlib.decompress(path.read_bytes())
            note_held(datetime.fromtimestamp(path.stat().st_mtime, UTC))
            return content
        except (OSError, zlib.error):
            return None  # A damaged copy is read again from the publisher.

    def write(self, url: str, content: bytes) -> None:
        path = self._path(url)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if not self._swept:
                self._swept = True
                before = time.time() - 86_400 * self._days
                for old in path.parent.glob("*.z"):
                    if old.stat().st_mtime < before:
                        old.unlink(missing_ok=True)
            partial = path.with_suffix(f".{time.monotonic_ns()}.partial")
            partial.write_bytes(zlib.compress(content, 1))
            partial.replace(path)
        except OSError:
            logging.getLogger(__name__).warning("A public file could not be kept on disk")


_ZIP_TAIL_BYTES = 65_536
_ZIP_LOCAL_HEAD = 30
# A local header repeats the name and adds fields of its own, which are short.
_ZIP_LOCAL_SPARE = 4_096
_ZIP_LIST_BYTES = 20_000_000


async def read_range(
    http: HttpGateway,
    settings: Settings,
    *,
    provider: str,
    url: str,
    allowed_hosts: tuple[str, ...],
    start: int,
    size: int,
    timeout_seconds: float = 120.0,
) -> bytes:
    """Bytes of a file from ``start`` on. A server that ignores the range is an error."""
    limit = min(PIECE_BYTES, settings.max_response_bytes)

    async def piece(at: int) -> bytes:
        last = min(at + limit, start + size) - 1
        result = await http.get(
            url,
            allowed_hosts=allowed_hosts,
            headers={"Range": f"bytes={at}-{last}", "Accept-Encoding": "identity"},
            timeout_seconds=timeout_seconds,
        )
        ensure_success(result, provider=provider)
        if result.status_code != 206 or len(result.content) != last - at + 1:
            raise UpstreamError(f"{provider} did not send the part of the file that was asked for")
        return result.content

    return b"".join([await piece(at) for at in range(start, start + size, limit)])


def _inflate(packed: bytes, size: int) -> bytes:
    """Unpack no more than one byte beyond the stated size, so a wrong size cannot fill memory."""
    return zlib.decompressobj(-15).decompress(packed, size + 1)


async def read_zip_members(
    http: HttpGateway,
    settings: Settings,
    *,
    provider: str,
    url: str,
    allowed_hosts: tuple[str, ...],
    wanted: Callable[[str], bool],
    max_bytes: int,
    timeout_seconds: float = 120.0,
) -> dict[str, bytes]:
    """Unpacked files out of a zip on a server, without a download of the whole zip.

    The list of files is at the end of a zip. So this reads the end first and then only the parts
    that are wanted. ``max_bytes`` limits what each file may unpack to.
    """
    source: dict[str, Any] = {
        "provider": provider,
        "url": url,
        "allowed_hosts": allowed_hosts,
        "timeout_seconds": timeout_seconds,
    }
    first = await http.get(
        url,
        allowed_hosts=allowed_hosts,
        headers={"Range": f"bytes=-{_ZIP_TAIL_BYTES}", "Accept-Encoding": "identity"},
        timeout_seconds=timeout_seconds,
    )
    ensure_success(first, provider=provider)
    found = _CONTENT_RANGE.fullmatch(first.header("content-range") or "")
    if first.status_code != 206 or found is None:
        raise UpstreamError(f"{provider} does not serve parts of {url}")
    tail, tail_start = first.content, int(found[1])
    at = tail.rfind(b"PK\x05\x06")
    if at < 0 or len(tail) < at + 22:
        raise UpstreamError(f"{url} is not a readable zip file")
    size, start = struct.unpack_from("<II", tail, at + 12)
    if start == 0xFFFFFFFF:
        raise UpstreamError(f"{url} is a zip of a kind this reader lacks")
    if size > _ZIP_LIST_BYTES:
        raise UpstreamResponseTooLarge(f"The list of files in {url} is {size:,} bytes")
    listing = (
        tail[start - tail_start : start - tail_start + size]
        if start >= tail_start
        else await read_range(http, settings, **source, start=start, size=size)
    )
    out: dict[str, bytes] = {}
    at = 0
    while listing[at : at + 4] == b"PK\x01\x02":
        method = struct.unpack_from("<H", listing, at + 10)[0]
        checksum, packed, full, name_size, extra, comment = struct.unpack_from(
            "<IIIHHH", listing, at + 16
        )
        offset = struct.unpack_from("<I", listing, at + 42)[0]
        name = listing[at + 46 : at + 46 + name_size].decode("utf-8", "replace")
        at += 46 + name_size + extra + comment
        if not wanted(name):
            continue
        if max(full, packed) > max_bytes:
            raise UpstreamResponseTooLarge(
                f"{name} in {url} unpacks to {max(full, packed):,} bytes. The limit here is "
                f"{max_bytes:,}."
            )
        # The last file has no room for the spare bytes before the list starts.
        room = min(_ZIP_LOCAL_HEAD + name_size + _ZIP_LOCAL_SPARE + packed, start - offset)
        part = await read_range(http, settings, **source, start=offset, size=room)
        local_name, local_extra = struct.unpack_from("<HH", part, 26)
        begin = _ZIP_LOCAL_HEAD + local_name + local_extra
        body = part[begin : begin + packed]
        if len(body) != packed or method not in (0, 8):
            raise UpstreamError(f"{name} in {url} cannot be read")
        try:
            content = body if method == 0 else await asyncio.to_thread(_inflate, body, full)
        except zlib.error as exc:
            raise UpstreamError(f"{name} in {url} is damaged") from exc
        if len(content) != full or zlib.crc32(content) != checksum:
            raise UpstreamError(f"{name} in {url} is damaged")
        out[name] = content
    return out
