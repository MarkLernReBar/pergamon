"""Check industry directory entries, offline or against their publishers.

    uv run python scripts/check_industry_directories.py
    uv run python scripts/check_industry_directories.py ny-dmv-facilities --live
    uv run python scripts/check_industry_directories.py my_entries.json --live --write

Without ``--live`` it checks the model and the IDs and contacts nobody. With ``--live`` it reads one
page of each directory through the real provider and prints one line for each. It never prints a
company. ``--write`` saves the row count and the day in the file the entry came from. ``--places``
asks again with the city and the postal code of one row, and that row must come back. ``--to-end``
reads a list without a count to its end and counts it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import PergamonError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers.industry_directories import (
    GetOptions,
    IndustryDirectoriesAdapter,
    Read,
    State,
    collect,
    has_fact,
)
from pergamon.providers.industry_directory_entries import (
    WEB_READERS,
    Directory,
    asked_industry,
    closeness,
    country_name,
    data_files,
    fact_name,
    merge_entries,
    parse_place,
    read_entries,
)
from pergamon.providers.industry_directory_readers import (
    HtmlCards,
    Question,
    Reader,
    _soup,
    plain_text,
    read_day,
)

_ROWS = 200
_MOST_PAGES = 400
_TRADE_ROWS = 10
# Answers that say this site does not want to be asked.
_REFUSED = frozenset((401, 403, 429))
_SHOWN = ("phone", "website", "street", "email")


@dataclass(frozen=True)
class Checks:
    trades: bool = False
    places: bool = False
    to_end: bool = False


@dataclass
class Result:
    entry: Directory
    counted: int | None = None
    people: int | None = None
    rows: int = 0
    shares: dict[str, float] = field(default_factory=dict)
    trades: dict[str, int | None] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    refused: bool = False

    def failed(self, error: PergamonError, before: str = "") -> None:
        """Keep the reason, and whether the site turned us away."""
        self.problems.append(before + error.message)
        status = getattr(error, "upstream_status", None)
        self.refused |= status in _REFUSED or isinstance(error, UpstreamRateLimited)


def load(names: Sequence[str]) -> tuple[dict[str, Directory], dict[str, Path]]:
    """Every entry to check, and the file it came from. Raises ValueError on a mistake."""
    given = [Path(name).resolve() for name in names if name.endswith(".json")]
    held: dict[Path, list[Directory]] = {}
    for path in map(Path.resolve, data_files()):
        try:
            held[path] = read_entries(path.read_bytes())
        except (OSError, ValueError) as exc:
            if not given or path in given:
                raise ValueError(f"{path.name} has a mistake: {exc}") from exc
            # Somebody may be writing that file right now. It says nothing about the given one.
            print(f"{path.name} has a mistake and was left out: {exc}"[:300], file=sys.stderr)
    held |= {path: read_entries(path.read_bytes()) for path in given}
    if given:
        # The same goes for an ID that two other files share.
        mine = {entry.id for path in given for entry in held[path]}
        seen: set[str] = set()
        for path in held.keys() - {*given}:
            twice = {entry.id for entry in held[path]} & seen - mine
            seen |= {entry.id for entry in held[path]}
            for name in sorted(twice):
                print(f"{name} is in two files, one of them {path.name}", file=sys.stderr)
            held[path] = [entry for entry in held[path] if entry.id not in twice]
    everything = merge_entries({str(path): entries for path, entries in held.items()})
    files = {entry.id: path for path, entries in held.items() for entry in entries}
    ids = {name for name in names if not name.endswith(".json")}
    if unknown := ids - everything.keys():
        raise ValueError(f"No entry has the ID {sorted(unknown)[0]}")
    wanted = {name for name, path in files.items() if name in ids or path in given or not names}
    return {name: everything[name] for name in everything if name in wanted}, files


def offline_problems(entry: Directory) -> list[str]:
    """Mistakes that the entry shows by itself."""
    found = []
    if re.search(r"(?i)\bbought\b", entry.limits) and not entry.bought:
        found.append('limits speak of bought data. Set "bought": true')
    for code, industry in entry.industries.items():
        for words in industry.words:
            try:
                fits = closeness(asked_industry(words), [code], industry.words)
            except PergamonError as exc:
                found.append(exc.message)
            else:
                if not fits:
                    found.append(f"nobody finds this list with its own words {words!r}")
    return found


async def check(adapter: IndustryDirectoriesAdapter, entry: Directory, asked: Checks) -> Result:
    result = Result(entry)
    result.problems += offline_problems(entry)
    reader = adapter.reader(entry)
    whole = Question(industries=tuple(entry.industries.values()))
    read = Read(entry, State(), industries=dict(entry.industries), question=whole)
    await collect(read, reader, _ROWS, most=1)
    if read.error:
        result.failed(read.error)
        return result
    result.rows, result.people = len(read.listings), read.state.people
    exact = not read.checked_here
    result.counted = read.state.total if exact else None
    if result.counted is None and read.state.done and exact:
        result.counted = len(read.listings)
    if not read.listings:
        result.problems.append("no listing on the first page")
        return result
    for fact in dict.fromkeys((*_SHOWN, *map(fact_name, entry.always))):
        found = sum(has_fact(listing, fact) for listing in read.listings)
        result.shares[fact] = found / len(read.listings)
    for fact in map(fact_name, entry.always):
        if result.shares[fact] < 0.8:
            missing = 1 - result.shares[fact]
            result.problems.append(f"{fact} is in always, but {missing:.0%} of rows lack it")
    try:
        if isinstance(reader, HtmlCards) and result.counted is None and entry.pages.last:
            result.counted = await _count_to_the_end(reader, entry, whole)
        if entry.item:
            options = GetOptions(id=str(read.listings[0]["id"]))
            await adapter.execute("listings.get", options, request_id="check")
        if asked.to_end and result.counted is None:
            result.counted = await _read_to_the_end(reader, entry, whole)
        result.problems += await _odd_dates(reader, entry)
        result.problems += _odd_license_days(read)
        if asked.places:
            await _places(reader, entry, read, result)
        if result.refused:
            return result
        for code, industry in entry.industries.items() if asked.trades else ():
            one = Read(entry, State(), question=Question(industries=(industry,)))
            # A few rows, because the first one can be a person.
            await collect(one, reader, _TRADE_ROWS, most=1)
            result.trades[code] = one.state.total if one.state.total is not None else None
            if one.error:
                result.failed(one.error, f"{code}: ")
            elif not one.listings:
                result.problems.append(f"{code}: no rows")
            if result.refused:
                break
    except PergamonError as exc:
        result.failed(exc)
    return result


async def _read_to_the_end(reader: Reader, entry: Directory, whole: Question) -> int | None:
    read = Read(entry, State(), industries=dict(entry.industries), question=whole)
    await collect(read, reader, 10**6, most=_MOST_PAGES)
    if read.error:
        raise read.error
    return len(read.listings) if read.state.done else None


async def _odd_dates(reader: Reader, entry: Directory) -> list[str]:
    """Rows whose last day is not written as the entry says are shown or hidden wrongly."""
    until = entry.active_until
    if until is None or entry.reader in WEB_READERS:
        return []
    batch = await reader.read(
        entry.model_copy(update={"active_until": None}), Question(), None, 200
    )
    days = [plain_text(row.get(until.source[0])) for _, row in batch.rows]
    odd = sum(day is not None and read_day(day, until.date) is None for day in days)
    layout = until.date or "2027-06-30. Name the format in date"
    return [f"{odd} of {len(days)} last days are not written as {layout}"] if odd else []


def _odd_license_days(read: Read) -> list[str]:
    """The day a license starts or ends is shown as 2027-06-30 for every list."""
    problems = []
    for part in ("issued", "expires"):
        held = [cast(dict[str, str], row.get("license") or {}).get(part) for row in read.listings]
        days = [day for day in held if day is not None]
        if odd := sum(len(day) != 10 or read_day(day, None) is None for day in days):
            problems.append(f"license.{part} is not a date in {odd} of {len(held)} rows")
    return problems


async def _places(reader: Reader, entry: Directory, read: Read, result: Result) -> None:
    """Ask with each part of a place that the rows give. A row must come back."""
    alone = entry.country[0] if len(entry.country) == 1 else ""
    for part in ("city", "postal_code", "county", "region"):
        for listing in read.listings:
            address = listing.get("address")
            held = address if isinstance(address, dict) else {}
            value = listing.get(part) if part == "county" else held.get(part)
            region = held.get("region") or "".join(entry.regions[:1])
            region = region if part in ("city", "county") else ""
            # CA alone would be California.
            country = country_name(str(held.get("country") or alone))
            if not value or not (country or region):
                continue
            if part == "county" and not str(value).lower().endswith((" county", " parish")):
                value = f"{value} County"
            try:
                place = parse_place(", ".join(str(t) for t in (value, region, country) if t))
            except PergamonError:
                continue
            one = Read(entry, State(), question=Question(place=place))
            await collect(one, reader, 1, most=3)
            asked_by = f"asked by {part.replace('_', ' ')}: "
            if one.error:
                result.failed(one.error, asked_by)
            elif not one.listings:
                result.problems.append(f"{asked_by}the row did not come back")
            break
        if result.refused:
            return


async def _count_to_the_end(reader: HtmlCards, entry: Directory, asked: Question) -> int | None:
    """Full pages before the last one, plus the rows on the last one."""
    page = await reader._page(entry, *reader._address(entry, {}, entry.pages.first))
    found = _soup(page).select_one(entry.pages.last or "")
    values = parse_qs(urlsplit(str(found.get("href"))).query) if found else {}
    number = (values.get(entry.pages.param) or [""])[0]
    if not number.isdigit() or not entry.pages.size:
        return None
    last = await reader.read(entry, asked, [0, int(number), 0], 1)
    return (int(number) - entry.pages.first) * entry.pages.size + len(last.rows)


async def check_all(
    entries: Sequence[Directory], asked: Checks = Checks(), *, proxy_dns: bool = False
) -> list[Result]:
    """One host at a time gets one request at a time. Different hosts run side by side."""
    settings = Settings()
    http = HttpGateway(settings, resolve_dns=not proxy_dns)
    held = {entry.id: entry for entry in entries}
    adapter = IndustryDirectoriesAdapter(settings, http, entries=lambda: held)
    hosts: dict[str, list[Directory]] = {}
    for entry in entries:
        hosts.setdefault(entry.host, []).append(entry)

    async def one_host(group: list[Directory]) -> list[Result]:
        results: list[Result] = []
        for entry in group:
            if any(result.refused for result in results):
                text = "not asked, because this site refused the request before"
                results.append(Result(entry, problems=[text]))
            else:
                results.append(await check(adapter, entry, asked))
        return results

    try:
        done = await asyncio.gather(*(one_host(group) for group in hosts.values()))
    finally:
        await http.close()
    return [result for group in done for result in group]


def save(results: Sequence[Result], files: dict[str, Path]) -> None:
    today = datetime.now(UTC).date().isoformat()
    for path in {files[result.entry.id] for result in results}:
        rows = json.loads(path.read_text(encoding="utf-8"))
        counts = {r.entry.id: r.counted for r in results if r.counted and not r.problems}
        for row in rows:
            if row["id"] in counts:
                row |= {"counted": counts[row["id"]], "counted_on": today}
        text = json.dumps(rows, indent=2, ensure_ascii=False)
        path.write_text(text + "\n", encoding="utf-8")


def show(results: Sequence[Result]) -> None:
    print(f"{'directory':<42}{'count':>9}{'people':>9}{'read':>6}", end="")
    print("".join(f"{name:>9}" for name in _SHOWN) + "  result")
    for result in results:
        counted = "unknown" if result.counted is None else f"{result.counted:,}"
        people = "" if result.people is None else f"{result.people:,}"
        shares = "".join(
            f"{result.shares[name]:>9.0%}" if name in result.shares else f"{'':>9}"
            for name in _SHOWN
        )
        state = "; ".join(result.problems) or "ok"
        print(f"{result.entry.id:<42}{counted:>9}{people:>9}{result.rows:>6}{shares}  {state}")
        for code, count in result.trades.items():
            words = result.entry.industries[code].label[:35]
            print(f"    {code:<8}{words:<36}{'read' if count is None else f'{count:,}':>9}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("names", nargs="*", metavar="FILE_OR_ID")
    parser.add_argument("--live", action="store_true", help="Read one page from each publisher.")
    parser.add_argument("--trades", action="store_true", help="Also count the rows of each trade.")
    parser.add_argument(
        "--places", action="store_true", help="Also ask by the city and postal code of one row."
    )
    parser.add_argument(
        "--to-end", action="store_true", help="Read a list without a count to its end."
    )
    parser.add_argument("--write", action="store_true", help="Save the counts. Needs --live.")
    parser.add_argument(
        "--proxy-dns",
        action="store_true",
        help="Let the HTTPS proxy look up names, for machines without a name server of their own.",
    )
    args = parser.parse_args()
    if (args.write or args.trades or args.places or args.to_end) and not args.live:
        parser.error("--write, --trades, --places and --to-end need --live")
    try:
        entries, files = load(args.names)
    except (OSError, ValueError, ValidationError) as exc:
        print(exc, file=sys.stderr)
        return 1
    if not args.live:
        web = sum(entry.reader in WEB_READERS for entry in entries.values())
        wrong = [(entry.id, text) for entry in entries.values() for text in offline_problems(entry)]
        for name, text in wrong:
            print(f"{name}: {text}", file=sys.stderr)
        valid = len(entries) - len({name for name, _ in wrong})
        print(f"{valid} entries are valid, {web} of all are web pages. Nobody was contacted.")
        return 1 if wrong else 0
    asked = Checks(trades=args.trades, places=args.places, to_end=args.to_end)
    results = asyncio.run(check_all([*entries.values()], asked, proxy_dns=args.proxy_dns))
    show(results)
    if args.write:
        save(results, files)
    return 1 if any(result.problems for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
