"""Reusable bounded bulk snapshots for keyless public files.

Public record sources often publish a CSV/CSV.GZ file instead of an API. This
module downloads that file through HttpGateway once, parses it into an in-process
snapshot, and lets adapters query the snapshot without re-fetching the whole file
for every request. Every snapshot keeps its source URL and fetch time.
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import io
import time
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_held

DEFAULT_TTL_SECONDS = 86_400.0
MAX_ROWS = 250_000


@dataclass(frozen=True)
class SnapshotTable:
    source_url: str
    fetched_at: datetime
    rows: tuple[dict[str, str], ...]


_CACHE: dict[str, tuple[float, SnapshotTable]] = {}
_LOCKS: dict[str, asyncio.Lock] = {}
_ROWS_CACHE: dict[str, tuple[float, tuple[dict[str, str], ...]]] = {}


def clear_snapshot_cache() -> None:
    """Clear cached snapshots (used by tests and explicit refreshes)."""
    _CACHE.clear()
    _LOCKS.clear()
    _ROWS_CACHE.clear()


async def load_csv_snapshot(
    http: HttpGateway,
    *,
    provider: str,
    url: str,
    allowed_hosts: tuple[str, ...],
    gzip_encoded: bool = False,
    encoding: str = "utf-8-sig",
    columns: tuple[str, ...] | None = None,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    timeout_seconds: float = 120.0,
) -> SnapshotTable:
    now = time.monotonic()
    cached = _CACHE.get(url)
    if cached is not None and cached[0] > now:
        note_held(cached[1].fetched_at)
        return cached[1]
    lock = _LOCKS.setdefault(url, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = _CACHE.get(url)
        if cached is not None and cached[0] > now:
            note_held(cached[1].fetched_at)
            return cached[1]
        result = await http.get(
            url,
            allowed_hosts=allowed_hosts,
            timeout_seconds=timeout_seconds,
        )
        ensure_success(result, provider=provider)
        try:
            content = gzip.decompress(result.content) if gzip_encoded else result.content
        except (OSError, EOFError, zlib.error) as exc:
            raise UpstreamError(f"{provider} sent a file that is cut off or not gzip") from exc
        text = content.decode(encoding, errors="replace").lstrip("\ufeff")
        reader = csv.DictReader(io.StringIO(text))
        # A changed file or a web page would otherwise fill every row with blanks.
        missing = set(columns or ()) - {name.strip() for name in reader.fieldnames or ()}
        if missing:
            raise UpstreamError(
                f"The {provider} file no longer has the columns {', '.join(sorted(missing))}, so "
                "this is not evidence that nothing exists"
            )
        rows: list[dict[str, str]] = []
        for raw in reader:
            row = {
                str(key).strip(): (value or "").strip()
                for key, value in raw.items()
                if key is not None
            }
            if columns is not None:
                row = {key: row.get(key, "") for key in columns}
            rows.append(row)
            if len(rows) > MAX_ROWS:
                raise ValueError(f"{provider} snapshot exceeds {MAX_ROWS} rows")
        if not rows:
            raise UpstreamError(f"The {provider} file has no rows, so it could not be searched")
        table = SnapshotTable(
            source_url=result.url,
            fetched_at=datetime.now(UTC),
            rows=tuple(rows),
        )
        _CACHE[url] = (time.monotonic() + ttl_seconds, table)
        return table
