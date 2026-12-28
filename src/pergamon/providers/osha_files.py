"""OSHA inspections and violations of the newest years, from daily files of the Labor Department.

Two zip files on data.dol.gov hold every inspection since 1972 and every violation, 1.5 and 2.3 GB.
The CSV parts inside are not packed, so byte ranges can read any stretch. The rows are not in order
of date. But nearly all recent ones lie near the end, spread over several parts. The lengths below
come from a read of both whole files on 26 December 2026.

- Inspections: the last 400 MB held all 419,714 opened since 2021 and all but 458 of 797,814
  opened since 2016. The last part alone held half of those opened since 2021.
- Violations: the last 200 MB lacked them for 2 of 229,353 inspections opened since 2021 that had
  any. The last 600 MB lacked them for 9 of 456,442 opened since 2016. The last part alone lacked
  them for 88,817 inspections, which then looked clean.

The rows go to a table on disk that SQLite deletes by itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import re
import sqlite3
import struct
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from operator import itemgetter
from typing import Literal

from pydantic import JsonValue

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_held

HOST = "data.dol.gov"
INSPECTIONS_URL = f"https://{HOST}/data-catalog/OSHA/inspection/OSHA_inspection.zip"
VIOLATIONS_URL = f"https://{HOST}/data-catalog/OSHA/violation/OSHA_violation.zip"
RECENT = "2021-01-01"
OLDER = "2016-01-01"

_INSPECTION_BYTES = 400_000_000
_VIOLATION_BYTES = {RECENT: 200_000_000, OLDER: 600_000_000}
_PIECE_BYTES = 20_000_000
_AT_ONCE = 4
_ZIP_END_BYTES = 65_536
_HEAD_BYTES = 4_096
_KEEP_SECONDS = 86_400.0
# Every full year in the files has more than 50,000 inspections, and OSHA cites more than half.
_FEWEST_A_YEAR = 40_000
_FEWEST_CITED = 0.4

Json = dict[str, JsonValue]
_INSPECTION_FIELDS = (
    "activity_nr estab_name site_address site_city site_state site_zip owner_type safety_hlth "
    "naics_code insp_type insp_scope nr_in_estab open_date close_case_date"
).split()
_VIOLATION_FIELDS = (
    "activity_nr citation_id delete_flag standard viol_type issuance_date abate_date "
    "current_penalty initial_penalty contest_date final_order_date nr_instances nr_exposed"
).split()
_NOTHING = frozenset({"", "nan", "NaN", "NaT", "None"})


# The zip file


@dataclass(frozen=True, slots=True)
class _Part:
    """One CSV file inside the zip. ``start`` and ``size`` place its text in the zip."""

    name: str
    start: int
    size: int
    columns: tuple[str, ...] = ()

    @property
    def end(self) -> int:
        return self.start + self.size


@dataclass(frozen=True, slots=True)
class _Zip:
    url: str
    total: int
    version: str | None
    parts: tuple[_Part, ...]


def directory_place(end: bytes) -> tuple[int, int]:
    """Size and place of the list of files, from the last bytes of a zip or a zip64."""
    at = end.rfind(b"PK\x05\x06")
    if at < 0 or at + 22 > len(end):
        raise UpstreamError("The OSHA file of the Labor Department is not a readable zip")
    size, start = struct.unpack_from("<II", end, at + 12)
    if 0xFFFFFFFF in (size, start):
        at = end.rfind(b"PK\x06\x06", 0, at)
        if at < 0 or at + 56 > len(end):
            raise UpstreamError("The OSHA file of the Labor Department is not a readable zip")
        size, start = struct.unpack_from("<QQ", end, at + 40)
    return size, start


def zip_parts(listing: bytes) -> list[_Part]:
    """The CSV files of a zip. ``start`` is still the place of the header before the text."""
    found: list[_Part] = []
    at = 0
    while at + 46 <= len(listing) and listing[at : at + 4] == b"PK\x01\x02":
        (method,) = struct.unpack_from("<H", listing, at + 10)
        packed, full, named, more, comment = struct.unpack_from("<IIHHH", listing, at + 20)
        (start,) = struct.unpack_from("<I", listing, at + 42)
        name = listing[at + 46 : at + 46 + named].decode("utf-8", "replace")
        extra = listing[at + 46 + named : at + 46 + named + more]
        at += 46 + named + more + comment
        place = 0
        while place + 4 <= len(extra):  # A zip64 keeps the values that do not fit here.
            kind, length = struct.unpack_from("<HH", extra, place)
            if kind == 1:
                wide = iter(struct.unpack_from(f"<{length // 8}Q", extra, place + 4))
                full = next(wide, full) if full == 0xFFFFFFFF else full
                packed = next(wide, packed) if packed == 0xFFFFFFFF else packed
                start = next(wide, start) if start == 0xFFFFFFFF else start
            place += 4 + length
        if not name.lower().endswith(".csv"):
            continue
        if method != 0 or packed != full:
            raise UpstreamError("The Labor Department now packs its OSHA files in another way")
        found.append(_Part(name, start, packed))
    if not found:
        raise UpstreamError("The OSHA zip of the Labor Department holds no CSV file")
    return found


class _Reader:
    def __init__(self, settings: Settings, http: HttpGateway, provider: str) -> None:
        self._http = http
        self._provider = provider
        self._piece = min(_PIECE_BYTES, settings.max_response_bytes)

    async def _get(self, url: str, wanted: str) -> HttpResult:
        result = await self._http.get(
            url,
            allowed_hosts=(HOST,),
            headers={"Range": f"bytes={wanted}", "Accept-Encoding": "identity"},
            timeout_seconds=120,
        )
        ensure_success(result, provider=self._provider)
        if result.status_code != 206:
            raise UpstreamError("The Labor Department no longer sends parts of its OSHA files")
        return result

    async def _bytes(self, file: _Zip, start: int, end: int) -> bytes:
        result = await self._get(file.url, f"{start}-{end - 1}")
        if (result.header("etag") or result.header("last-modified")) != file.version:
            raise UpstreamError(
                "The Labor Department replaced its OSHA file during the read. Try again"
            )
        if len(result.content) != end - start:
            raise UpstreamError("The Labor Department sent a different part of its OSHA file")
        return result.content

    async def open(self, url: str) -> _Zip:
        last = await self._get(url, f"-{_ZIP_END_BYTES}")
        place = re.fullmatch(r"bytes (\d+)-\d+/(\d+)", last.header("content-range") or "")
        if place is None:
            raise UpstreamError("The Labor Department did not say how long its OSHA file is")
        first, total = int(place[1]), int(place[2])
        size, start = directory_place(last.content)
        if start < first or start + size > total:
            raise UpstreamError("The OSHA file of the Labor Department is not a readable zip")
        parts = zip_parts(last.content[start - first : start - first + size])
        version = last.header("etag") or last.header("last-modified")
        return _Zip(last.url, total, version, tuple(parts))

    async def part(self, file: _Zip, part: _Part) -> _Part:
        """The part with the true place of its first row and with the names of its columns."""
        head = await self._bytes(file, part.start, min(part.start + _HEAD_BYTES, file.total))
        if head[:4] != b"PK\x03\x04":
            raise UpstreamError("The OSHA file of the Labor Department is not a readable zip")
        begin = 30 + sum(struct.unpack_from("<HH", head, 26))
        stop = head.find(b"\n", begin)
        if stop < 0:
            raise UpstreamError("The Labor Department changed the columns of its OSHA file")
        line = head[begin:stop].decode("utf-8-sig", "replace").strip()
        text = stop + 1 - begin
        return _Part(
            part.name,
            part.start + begin + text,
            part.size - text,
            tuple(name.casefold() for name in next(csv.reader([line]), [])),
        )

    async def lines(
        self,
        file: _Zip,
        part: _Part,
        start: int,
        end: int,
        use: Callable[[tuple[str, ...], bytes], None],
    ) -> None:
        """Give ``use`` the whole lines after ``start``, up to the line that holds ``end``.

        So a later read that ends where this one started has every line once.
        """
        start, stop = max(start, part.start), min(end, part.end)
        if start >= stop:
            return
        rest: bytes | None = b"" if start == part.start else None
        waiting: deque[asyncio.Task[bytes]] = deque()
        at = start
        try:
            while waiting or at < stop:
                while at < stop and len(waiting) < _AT_ONCE:
                    upto = min(at + self._piece, stop)
                    waiting.append(asyncio.create_task(self._bytes(file, at, upto)))
                    at = upto
                body = await waiting.popleft()
                if rest is None:  # The first line began before this stretch.
                    cut = body.find(b"\n") + 1
                    if not cut:
                        continue
                    body, rest = body[cut:], b""
                body = rest + body
                cut = body.rfind(b"\n") + 1
                rest = body[cut:]
                if cut:
                    await asyncio.to_thread(use, part.columns, body[:cut])
            if stop < part.end:
                body = await self._bytes(file, stop, min(stop + _HEAD_BYTES, part.end))
                cut = body.find(b"\n") + 1
                if not cut:
                    raise UpstreamError("The Labor Department changed the lines of its OSHA file")
                rest = (rest or b"") + body[:cut]
            if rest:
                await asyncio.to_thread(use, part.columns, rest)
        finally:
            for task in waiting:
                task.cancel()


# The table


def _values(
    columns: tuple[str, ...], body: bytes, wanted: Sequence[str]
) -> Iterator[tuple[str, ...]]:
    if not set(wanted) <= set(columns):
        raise UpstreamError("The Labor Department changed the columns of its OSHA file")
    pick = itemgetter(*(columns.index(name) for name in wanted))
    for row in csv.reader(body.decode("utf-8", "replace").splitlines()):
        if len(row) == len(columns):
            yield pick(row)
        elif row:
            raise UpstreamError("The Labor Department changed the rows of its OSHA file")


def _text(value: str) -> str | None:
    if value in _NOTHING:
        return None
    return " ".join(value.split()) or None if " " in value else value


def _day(value: str) -> str | None:
    return value[:10] if value[4:5] == "-" == value[7:8] else None


def _whole(value: str) -> int | None:
    value = value.removesuffix(".0").strip()
    return int(value) if value.isdecimal() else None


def _money(value: str) -> float | None:
    if value in _NOTHING:
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise UpstreamError("The Labor Department sent a fine that is not a number") from exc


def _number(value: str) -> int:
    found = _whole(value)
    if found is None:
        raise UpstreamError("An OSHA row of the Labor Department has no inspection number")
    return found


def look(name: str) -> str:
    """A name as it is compared, so that Straße finds STRASSE."""
    return name.casefold().upper()


@dataclass(frozen=True, slots=True)
class Find:
    """What a search asks of the table. ``since`` and ``until`` are days."""

    words: tuple[str, ...] = ()
    state: str | None = None
    city: str | None = None
    zip_code: str | None = None
    naics: str | None = None
    kinds: tuple[str, ...] = ()
    since: str | None = None
    until: str | None = None
    min_penalty: float | None = None
    violations_only: bool = False
    sort: Literal["penalty", "newest"] = "penalty"
    limit: int = 20
    offset: int = 0


@dataclass(slots=True)
class Covered:
    since: str
    file_date: str
    newest: str | None
    inspections: int
    violations: int
    by_year: dict[str, int]
    thin: list[str]


class _Table:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # An empty name makes SQLite keep the table in a file that it deletes.
        self._db = sqlite3.connect("", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._numbers: set[int] = set()
        numbers = "current_penalty REAL, initial_penalty REAL"
        fields = ", ".join(f for f in _VIOLATION_FIELDS[1:] if not f.endswith("_penalty"))
        self._db.executescript(
            "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF; PRAGMA cache_size=-65536;"
            "CREATE TABLE inspection (activity_nr INTEGER PRIMARY KEY, "
            f"{', '.join(_INSPECTION_FIELDS[1:])}, look);"
            f"CREATE TABLE violation (activity_nr INTEGER, {fields}, {numbers});"
        )

    def add_inspections(self, columns: tuple[str, ...], body: bytes) -> None:
        def rows() -> Iterator[tuple[object, ...]]:
            for row in _values(columns, body, _INSPECTION_FIELDS):
                if row[12] < OLDER:
                    continue
                name = _text(row[1])
                if name is None:
                    raise UpstreamError("An OSHA inspection has no name")
                same = name.isascii() and name == name.upper()
                yield (
                    _number(row[0]), name, *(_text(v) for v in row[2:11]), _whole(row[11]),
                    _day(row[12]), _day(row[13]), None if same else look(name),
                )  # fmt: skip

        marks = ", ".join("?" * (len(_INSPECTION_FIELDS) + 1))
        with self._lock:
            self._db.executemany(f"INSERT OR REPLACE INTO inspection VALUES ({marks})", rows())

    def add_violations(self, columns: tuple[str, ...], body: bytes) -> None:
        """Only rows of inspections in the table. A date of issue can be wrong by many years."""
        with self._lock:
            if not self._numbers:
                kept = self._db.execute("SELECT activity_nr FROM inspection")
                self._numbers = {row[0] for row in kept}
        wanted = self._numbers

        def rows() -> Iterator[tuple[object, ...]]:
            for row in _values(columns, body, _VIOLATION_FIELDS):
                number = _number(row[0])
                if number not in wanted:
                    continue
                days = (_day(row[5]), _day(row[6]), _day(row[9]), _day(row[10]))
                yield (
                    number, _text(row[1]), _text(row[2]), _text(row[3]), _text(row[4]),
                    *days, _whole(row[11]), _whole(row[12]), _money(row[7]), _money(row[8]),
                )  # fmt: skip

        marks = ", ".join("?" * len(_VIOLATION_FIELDS))
        with self._lock:
            self._db.executemany(f"INSERT INTO violation VALUES ({marks})", rows())

    def finish(self, since: str, file_date: str) -> Covered:
        """Add up the fines of each inspection and see which years look incomplete."""
        self._numbers = set()
        with self._lock:
            self._db.executescript(
                "DROP TABLE IF EXISTS total;"
                "CREATE TABLE total (activity_nr INTEGER PRIMARY KEY, violations, fines);"
                "INSERT INTO total SELECT activity_nr, sum(delete_flag IS NULL), "
                "total(CASE WHEN delete_flag IS NULL THEN current_penalty END) "
                "FROM violation GROUP BY activity_nr;"
                "CREATE INDEX IF NOT EXISTS by_number ON violation (activity_nr);"
            )
            years = self._db.execute(
                "SELECT substr(open_date, 1, 4), count(*), count(total.activity_nr), "
                "max(open_date), total(total.violations) FROM inspection "
                "LEFT JOIN total USING (activity_nr) WHERE open_date >= ? GROUP BY 1 ORDER BY 1",
                (since,),
            ).fetchall()
        if not years:
            raise UpstreamError("The Labor Department's OSHA file has no recent inspections")
        full = [row for row in years if row[0] < file_date[:4]]
        return Covered(
            since=since,
            file_date=file_date,
            newest=max(row[3] for row in years),
            inspections=sum(row[1] for row in years),
            violations=int(sum(row[4] for row in years)),
            by_year={row[0]: row[1] for row in years},
            thin=[y for y, n, cited, *_ in full if n < _FEWEST_A_YEAR or cited < n * _FEWEST_CITED],
        )

    def search(self, find: Find) -> tuple[int, list[Json]]:
        where = ["open_date >= ?"]
        given: list[str | float] = [find.since or OLDER]

        def add(test: str, *values: str | float) -> None:
            where.append(test)
            given.extend(values)

        for word in find.words:
            add("instr(coalesce(look, estab_name), ?)", look(word))
        if find.state:
            add("site_state = ?", find.state)
        if find.city:
            add("upper(site_city) = ?", find.city.upper())
        if find.zip_code:
            add("site_zip = ?", find.zip_code)
        if find.naics:
            add("substr(naics_code, 1, ?) = ?", len(find.naics), find.naics)
        if find.kinds:
            add(f"insp_type IN ({', '.join('?' * len(find.kinds))})", *find.kinds)
        if find.until:
            add("open_date <= ?", find.until)
        if find.min_penalty:
            add("total.fines >= ?", find.min_penalty)
        if find.violations_only:
            add("total.violations > 0")
        first = "coalesce(total.fines, 0) DESC, coalesce(total.violations, 0) DESC, "
        order = (first if find.sort == "penalty" else "") + "open_date DESC, activity_nr DESC"
        source = f"FROM inspection LEFT JOIN total USING (activity_nr) WHERE {' AND '.join(where)}"
        with self._lock:
            (count,) = self._db.execute(f"SELECT count(*) {source}", given).fetchone()
            rows = self._db.execute(
                f"SELECT inspection.* {source} ORDER BY {order} LIMIT ? OFFSET ?",
                (*given, find.limit, find.offset),
            ).fetchall()
        return count, [dict(row) for row in rows]

    def inspection(self, number: int) -> Json | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM inspection WHERE activity_nr = ?", (number,)
            ).fetchone()
        return dict(row) if row else None

    def violations(self, numbers: Sequence[int]) -> dict[str, list[Json]]:
        """Rows by inspection, deleted ones included. An inspection without a row is left out."""
        found: dict[str, list[Json]] = {}
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM violation WHERE activity_nr IN ({', '.join('?' * len(numbers))}) "
                "ORDER BY activity_nr, citation_id",
                tuple(numbers),
            ).fetchall()
        for row in rows:
            found.setdefault(str(row["activity_nr"]), []).append(dict(row))
        return found


@dataclass(slots=True)
class Held:
    """The table and what it covers. ``read_from`` is where the read of violations began."""

    table: _Table
    violations: _Zip
    read_from: int
    covered: Covered
    until: float
    read_at: datetime = field(default_factory=lambda: datetime.now(UTC))


class OshaFiles:
    """Read once a day. Callers that arrive together share one read."""

    def __init__(self, settings: Settings, http: HttpGateway, provider: str) -> None:
        self._reader = _Reader(settings, http, provider)
        self._held: Held | None = None
        self._lock = asyncio.Lock()
        self._running: dict[str, asyncio.Task[Held]] = {}

    async def since(self, first: str) -> Held:
        """The table with every inspection opened since ``RECENT`` or ``OLDER``."""
        held = self._fresh(first)
        if held:
            note_held(held.read_at)
            return held
        task = self._running.get(first)
        if task is None or task.done():
            task = asyncio.create_task(self._ensure(first))
            # A caller that gives up does not end the read, and nobody may be left to see it fail.
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._running[first] = task
        return await asyncio.shield(task)

    def _fresh(self, first: str) -> Held | None:
        held = self._held
        good = held and held.until > time.monotonic() and held.covered.since <= first
        return held if good else None

    async def _ensure(self, first: str) -> Held:
        async with self._lock:
            held = self._fresh(first)
            if held is None and (kept := self._fresh(RECENT)):
                with contextlib.suppress(_Replaced):
                    held = await self._go_back(kept)
                    note_held(held.read_at)
            self._held = held or await self._read(first)
            return self._held

    async def _stretch(
        self, file: _Zip, start: int, end: int, use: Callable[[tuple[str, ...], bytes], None]
    ) -> None:
        inside = [part for part in file.parts if part.start + part.size > start]
        for part in await asyncio.gather(*(self._reader.part(file, part) for part in inside)):
            await self._reader.lines(file, part, start, end, use)

    async def _read(self, first: str) -> Held:
        table = _Table()
        inspections = await self._reader.open(INSPECTIONS_URL)
        violations = await self._reader.open(VIOLATIONS_URL)
        await self._stretch(
            inspections,
            max(0, inspections.total - _INSPECTION_BYTES),
            inspections.total,
            table.add_inspections,
        )
        start = max(0, violations.total - _VIOLATION_BYTES[first])
        await self._stretch(violations, start, violations.total, table.add_violations)
        named = re.search(r"20\d\d-\d\d-\d\d", violations.parts[-1].name)
        if named is None:
            raise UpstreamError("The Labor Department's OSHA file no longer says its day")
        covered = await asyncio.to_thread(table.finish, first, named[0])
        return Held(table, violations, start, covered, time.monotonic() + _KEEP_SECONDS)

    async def _go_back(self, held: Held) -> Held:
        """Add the violations of the years before, which lie in front of those already read."""
        file = await self._reader.open(VIOLATIONS_URL)
        if (file.version, file.total) != (held.violations.version, held.violations.total):
            raise _Replaced
        start = max(0, file.total - _VIOLATION_BYTES[OLDER])
        self._held = None  # A read that fails half way must not leave its rows in use.
        await self._stretch(file, start, held.read_from, held.table.add_violations)
        covered = await asyncio.to_thread(held.table.finish, OLDER, held.covered.file_date)
        return replace(held, read_from=start, covered=covered)


class _Replaced(Exception):
    """The publisher put up a new file since the last read."""
