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

import soupsieve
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
    Row,
    _soup,
    plain_text,
    read_day,
)

_ROWS = 200
_MOST_PAGES = 400
_TRADE_ROWS = 10
_PLACE_ROWS = 20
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
    found = [*fixed_dates(entry), *broken_selectors(entry)]
    if lost := entry.unknown_area():
        found.append(
            f"area names {', '.join(lost)}, which is no town or county of the state. Name the "
            "counties, such as Nassau County and Suffolk County for Long Island"
        )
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


def broken_selectors(entry: Directory) -> list[str]:
    """CSS selectors that the reader could not use, which nobody sees before the first read."""
    pages, item = entry.pages, entry.item
    given = [pages.page_form, pages.script]
    if entry.reader == "html_cards":
        given += [pages.rows, pages.frame, pages.last, pages.more]
        # The count can also be an expression, written as text:EXPRESSION.
        given += [pages.total] if not (pages.total or "").startswith("text:") else []
        given += [name for name in entry.sources if not name.startswith("each.")]
        given += entry.headings.values()
    if item and (item.html or entry.reader == "html_cards"):
        given += [name for column in item.columns.values() for name in column.source]
    found = []
    for text in dict.fromkeys(filter(None, given)):
        selector = text.partition("@")[0].strip()
        try:
            soupsieve.compile(selector or "*")
        except (soupsieve.SelectorSyntaxError, NotImplementedError) as exc:
            found.append(f"{text!r} is no CSS selector: {str(exc).splitlines()[0]}")
    return found


_FIXED_DAY = re.compile(
    r"(?<!\d)(?:20[12]\d)[-/]?(?:0[1-9]|1[0-2])[-/]?(?:0[1-9]|[12]\d|3[01])(?!\d)"
)
_FIXED_YEAR = re.compile(r"(?<!\d)20[12]\d(?!\d)|[-/][123]\d$")
_TIME_COLUMN = re.compile(
    r"(?i)year|yr|date|expir|issue|season|until|day|renew|updat|_to$|_from$|ann[e\u00e9]e|a_enq|jahr"
)


def fixed_dates(entry: Directory) -> list[str]:
    """Days and years in a filter. They are right today, and wrong or empty next year."""
    rules = [
        (rule.column, value)
        for rule in entry.active
        for value in (rule.value if isinstance(rule.value, list) else [rule.value])
    ]
    for named in (entry.active_words, entry.not_words):
        for column, texts in named.items():
            rules += [(column, text) for text in ([texts] if isinstance(texts, str) else texts)]
    return [
        f"{column} is held to {value}, which is a fixed date. Use active_until, newest or a "
        "moving date such as {today-365} or {year}"
        for column, value in rules
        if _FIXED_DAY.search(str(value))
        or (_TIME_COLUMN.search(column) and _FIXED_YEAR.search(str(value)))
    ]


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
    result.problems += _elsewhere(read)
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
        result.problems += await _joined(reader, entry)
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


_PHONE = re.compile(r"(?<![\d-])\(?\d{3}\)?[ ./-]{0,3}\d{3}[ .-]{1,3}\d{4}(?!\d)")
_TOWN_LINE = re.compile(r"\b[A-Z]{2},? +(\d{5})(?:-\d{4})?\b")
_ENDING = re.compile(r"(?i)\b(?:llc|l\.l\.c|inc|corp|ltd|llp)\b")
# One firm can have two names or two owners.
_TWO_NAMES = re.compile(
    r"(?i)\b(?:d\W?b\W?a|t/a|a\W?k\W?a|f\W?k\W?a|c/o|and|of|by|member|partner|parent|"
    r"formerly|division)\b|[&/;()]"
)


def joined_firms(entry: Directory, rows: Sequence[Row]) -> list[int]:
    """Numbers of the rows that seem to hold two firms: two of everything in cells made for one.

    One sign alone proves nothing. Many firms print two phones, and some have two licenses.
    """
    return [n for n, row in enumerate(rows) if len(_signs_of_two(entry, row)) > 1]


def _signs_of_two(entry: Directory, row: Row) -> set[str]:
    def cells(*fields: str) -> list[str]:
        columns = [entry.columns[name] for name in fields if name in entry.columns]
        names = dict.fromkeys(name for column in columns for name in column.source)
        # A list holds the rows of one company, which the entry joins on purpose.
        return [str(v) for name in names if (v := row.get(name)) and not isinstance(v, list)]

    found = set()
    if any(len({*_PHONE.findall(cell)}) > 1 for cell in cells("phone")):
        found.add("phones")
    address = cells("address.street", "address.city", "address.postal_code")
    zips = [{*_TOWN_LINE.findall(cell)} for cell in address]
    codes = [cell.replace("|", " ").split() for cell in cells("address.postal_code")]
    # A cell with a street too has a house number that looks like a postal code.
    zips += [{*held} for held in codes if all(re.fullmatch(r"\d{5}", code) for code in held)]
    # One firm can print where it is and where its mail goes.
    mail = any(re.search(r"(?i)\bmail(?:ing)?\b", cell) for cell in address)
    if any(len(held) > 1 for held in zips) and not mail:
        found.add("postal codes")
    numbers = [cell.replace("|", " ").split() for cell in cells("license.number")]
    if any(len({*held}) > 1 and _one_shape(held) for held in numbers):
        found.add("license numbers")
    for name in (row.get(name) for name in entry.name_column.source):
        if not isinstance(name, str):
            continue
        ends = [*_ENDING.finditer(name)]
        # The words between two endings are the name of the second firm.
        if len(ends) > 1 and not _TWO_NAMES.search(name[ends[0].end() : ends[-1].start()]):
            found.add("company names")
    return found


def _one_shape(texts: Sequence[str]) -> bool:
    """Numbers such as DL01234 and DL05678 are of one kind. A number and its class are not."""
    shapes = {re.sub(r"[A-Za-z]", "a", re.sub(r"\d", "0", text)) for text in texts}
    return len(shapes) == 1 and "0" in shapes.pop()


async def _read_to_the_end(reader: Reader, entry: Directory, whole: Question) -> int | None:
    read = Read(entry, State(), industries=dict(entry.industries), question=whole)
    await collect(read, reader, 10**6, most=_MOST_PAGES)
    if read.error:
        raise read.error
    return len(read.listings) if read.state.done else None


async def _joined(reader: Reader, entry: Directory) -> list[str]:
    """Every row of a file, because one layout can go wrong on the last page only."""
    if entry.reader != "table_file":
        return []
    batch = await reader.read(entry, Question(), None, 10**6)
    held = joined_firms(entry, [row for _, row in batch.rows])
    if not held:
        return []
    return [
        f"{len(held)} of {len(batch.rows)} rows seem to join two firms, the first one is row "
        f"{held[0] + 1}. Two phones, postal codes, license numbers or names stand in one row"
    ]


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


def _elsewhere(read: Read) -> list[str]:
    """A register of a state holds some firms from other states. When most are from elsewhere, the
    list is not about that state, and nobody who asks for theirs finds them."""
    regions = {*read.entry.regions}
    held = [cast(dict[str, str], row.get("address") or {}) for row in read.listings]
    states = [address["region"] for address in held if address.get("region")]
    away = [state for state in states if state not in regions]
    if not regions or len(away) * 3 <= len(states) * 2:
        return []
    return [
        f"{len(away)} of {len(states)} rows are in other states than regions names, such as "
        f"{away[0]}. Leave regions out, or use mostly"
    ]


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
    # A file is here already, so rows of every kind can be tried without another request.
    tries = _PLACE_ROWS if entry.reader == "table_file" else 1
    for part in ("city", "postal_code", "county", "region"):
        tried = lost = 0
        step = max(1, len(read.listings) // (2 * tries)) if tries > 1 else 1
        asked_by = f"asked by {part.replace('_', ' ')}: "
        for listing in read.listings[::step]:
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
            tried += 1
            if one.error:
                result.failed(one.error, asked_by)
                break
            lost += not one.listings
            if tried == tries:
                break
        # A few rows have a place abroad or a slip of the pen in it.
        if lost * 5 > tried:
            told = "the row" if tried == 1 else f"{lost} of {tried} rows"
            result.problems.append(f"{asked_by}{told} did not come back")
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


async def _checked(adapter: IndustryDirectoriesAdapter, entry: Directory, asked: Checks) -> Result:
    """One list that goes wrong in a way nobody expected fails alone, not with all the others."""
    try:
        return await check(adapter, entry, asked)
    except Exception as exc:
        return Result(entry, problems=[f"the check stopped with {type(exc).__name__}: {exc}"])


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
                results.append(await _checked(adapter, entry, asked))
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
