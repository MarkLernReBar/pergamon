"""Every hotel in Texas that collects the state's hotel tax, and the company that files it.

The Comptroller lists the permits every day with the name and place of each hotel and the day the
permit starts, which can lie ahead. The list has only the number of the taxpayer. The list of
franchise taxpayers has the name behind that number for companies, and none for private people.

A permit goes with the company and not with the building. So a hotel that is sold gets a new one,
and an earlier permit at the same address tells a sale from a new hotel.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections import defaultdict
from dataclasses import astuple, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from weakref import WeakKeyDictionary

from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_held
from pergamon.providers.bulk_files import DiskCache, Memory, free_memory
from pergamon.providers.rental_managers import _kind as _name_kind

HOST = "data.texas.gov"
PUBLISHER = "Texas Comptroller of Public Accounts"
LICENSE = "Texas hotel tax permits are a public record of the state."
_PERMITS, _TAXPAYERS = "hdzd-884n", "9cir-efmm"
PAGE = f"https://{HOST}/d/{_PERMITS}"
_TTL_SECONDS = 12 * 3_600
_MOST_ROWS = 50_000
_NAMES_AT_ONCE = 200
_MOST_OWNED = 1_000
# The list of taxpayers has millions of rows. A first question took up to 80 seconds, later ones 1.
_NAMES_SECONDS = 15.0
# Hotels and motels, travellers' accommodation in general, and bed and breakfasts. The other codes
# are mostly homes, camps and trailer parks.
_KINDS = {"721110": "hotel or motel", "721000": "lodging", "721191": "bed and breakfast"}
_COLUMNS = (
    "tp_number loc_number loc_name address_number address_text loc_city loc_zip loc_state naics "
    "resp_begin_date out_of_business_date"
).split()
_LODGING = re.compile(
    r"\b(?:hotel\w*|motel\w*|inns?|suites?|lodg\w+|resorts?|cabins?|ranch|cottages?|marriott|hilton"
    r"|hyatt|aloft|haven|hostel|rv|b ?& ?b|bed|villas?|court|motor)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class HotelPermit:
    number: str
    taxpayer: str
    name: str
    kind: str
    street: str
    city: str
    zip: str
    starts: str
    # An earlier permit at the address means that another company ran a hotel there.
    first_at_address: bool


@dataclass(frozen=True, slots=True)
class HotelPermits:
    permits: tuple[HotelPermit, ...]
    updated: str
    private: int


def _text(row: dict[str, Any], name: str) -> str:
    return " ".join(str(row.get(name) or "").split())


def _door(row: dict[str, Any]) -> tuple[str, str, str]:
    """The street number, the first telling word of the street and the ZIP code."""
    street = re.findall(r"[A-Z0-9]{2,}", _text(row, "address_text").upper())
    number = _text(row, "address_number")
    named = [word for word in street if word != number and word not in ("NORTH", "SOUTH")]
    return number, (named or [""])[0], _text(row, "loc_zip")[:5]


def _street(row: dict[str, Any]) -> str:
    """The file repeats the number in the street for some rows, as in 1009 1009 TX 21."""
    number, street = _text(row, "address_number"), _text(row, "address_text")
    return street if number and street.startswith(f"{number} ") else f"{number} {street}".strip()


def may_be_a_person(name: str) -> bool:
    """Whether a permit's name shows neither a company nor a place to stay."""
    return _name_kind(name) != "company" and not _LODGING.search(name)


def parse(rows: list[Any], updated: str) -> HotelPermits:
    held: defaultdict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if not isinstance(row, dict) or not {"tp_number", "loc_name", "resp_begin_date"} <= {*row}:
            raise UpstreamError("Texas changed the columns of its hotel tax permits")
        held[_door(row)].append(row)
    found = []
    private = 0
    for door, group in held.items():
        for row in group:
            # A number that starts with 2 can hold a private person's tax number.
            taxpayer = _text(row, "tp_number")
            if row.get("out_of_business_date") or taxpayer.startswith("2"):
                continue
            name = _text(row, "loc_name")
            if _name_kind(name) == "person" and not _LODGING.search(name):
                private += 1
                continue
            starts = _text(row, "resp_begin_date")[:10]
            found.append(
                HotelPermit(
                    number=f"{taxpayer}-{_text(row, 'loc_number')}",
                    taxpayer=taxpayer,
                    name=name,
                    kind=_KINDS[_text(row, "naics")],
                    street=_street(row),
                    city=_text(row, "loc_city"),
                    zip=door[2],
                    starts=starts,
                    first_at_address=not any(
                        _text(other, "resp_begin_date")[:10] < starts for other in group
                    ),
                )
            )
    return HotelPermits(tuple(found), updated, private)


class TexasHotels:
    def __init__(self) -> None:
        self._memory = Memory(_TTL_SECONDS)
        self._names: dict[str, tuple[datetime, tuple[str, str] | None]] = {}

    async def permits(
        self, http: HttpGateway, token: str | None, disk: DiskCache | None = None
    ) -> HotelPermits:
        """Every open permit. A copy on disk saves the slow read for the rest of the day."""
        copy = f"{PAGE}#{datetime.now(UTC).date().isoformat()}"

        async def build() -> HotelPermits:
            held = await asyncio.to_thread(disk.read, copy) if disk else None
            if held is not None:
                kept, updated, private = json.loads(held)
                return HotelPermits(tuple(HotelPermit(*one) for one in kept), updated, private)
            found = await asyncio.to_thread(parse, *await read())
            if disk:  # Only the checked permits, so no private person's number is kept.
                content = json.dumps([[*map(astuple, found.permits)], found.updated, found.private])
                await asyncio.to_thread(disk.write, copy, content.encode())
            free_memory()
            return found

        async def read() -> tuple[list[Any], str]:
            rows = await _ask(
                http,
                token,
                _PERMITS,
                {
                    "$select": ",".join(_COLUMNS),
                    "$where": f"loc_state='TX' and naics in({_quoted(_KINDS)})",
                    "$limit": _MOST_ROWS,
                },
            )
            if not 0 < len(rows) < _MOST_ROWS:
                raise UpstreamError("Texas sent an unexpected number of hotel tax permits")
            about = await http.get(
                f"https://{HOST}/api/views/{_PERMITS}.json",
                allowed_hosts=(HOST,),
                headers=_h(token),
            )
            ensure_success(about, provider=PUBLISHER)
            held = about.json()
            stamp = held.get("rowsUpdatedAt") if isinstance(held, dict) else None
            if not isinstance(stamp, int):
                raise UpstreamError("Texas no longer dates its hotel tax permits")
            return rows, datetime.fromtimestamp(stamp, UTC).date().isoformat()

        return await self._memory.remember("permits", build)

    async def names(
        self, http: HttpGateway, token: str | None, taxpayers: set[str]
    ) -> dict[str, tuple[str, str]]:
        """The company behind each number, with the town of its office."""
        old = datetime.now(UTC) - timedelta(seconds=_TTL_SECONDS)
        self._names = {number: held for number, held in self._names.items() if held[0] > old}
        wanted = sorted(taxpayers - self._names.keys())
        for number in taxpayers & self._names.keys():
            note_held(self._names[number][0])
        try:
            async with asyncio.timeout(_NAMES_SECONDS):
                for at in range(0, len(wanted), _NAMES_AT_ONCE):
                    some = wanted[at : at + _NAMES_AT_ONCE]
                    where = f"taxpayer_number in({_quoted(some)})"
                    found = await self._companies(http, token, where)
                    read_at = datetime.now(UTC)
                    self._names |= {number: (read_at, found.get(number)) for number in some}
        except TimeoutError as error:
            raise UpstreamError("Texas did not name the taxpayers in time") from error
        return {number: name for number in taxpayers if (name := self._names[number][1])}

    async def owned_by(
        self, http: HttpGateway, token: str | None, words: frozenset[str]
    ) -> dict[str, tuple[str, str]]:
        """Companies whose name holds every word, of which only some have a hotel."""
        like = [
            f"upper(taxpayer_name) like '%{word.upper()}%'"
            for word in sorted(words)
            if word.isalnum()
        ]
        found = await self._companies(http, token, " and ".join(like))
        if len(found) >= _MOST_OWNED:
            raise InvalidOptions("Too many Texas companies have these words. Add a word to owner")
        return found

    @staticmethod
    async def _companies(
        http: HttpGateway, token: str | None, where: str
    ) -> dict[str, tuple[str, str]]:
        columns = ("taxpayer_number", "taxpayer_name", "taxpayer_city", "taxpayer_state")
        rows = await _ask(
            http,
            token,
            _TAXPAYERS,
            {"$select": ",".join(columns), "$where": where, "$limit": _MOST_OWNED},
        )
        if any(not isinstance(row, dict) or not {*columns[:2]} <= {*row} for row in rows):
            raise UpstreamError("Texas changed the columns of its franchise taxpayers")
        return {
            _text(row, columns[0]): (
                _text(row, columns[1]),
                ", ".join(filter(None, (_text(row, columns[2]).title(), _text(row, columns[3])))),
            )
            for row in rows
        }


def _quoted(values: Any) -> str:
    return ",".join(f"'{value}'" for value in values)


def _h(token: str | None) -> dict[str, str] | None:
    return {"X-App-Token": token} if token else None


async def _ask(
    http: HttpGateway, token: str | None, table: str, params: dict[str, Any]
) -> list[Any]:
    result = await http.get(
        f"https://{HOST}/resource/{table}.json",
        allowed_hosts=(HOST,),
        params=params,
        headers=_h(token),
        timeout_seconds=60.0,
    )
    ensure_success(result, provider=PUBLISHER)
    rows = result.json()
    if not isinstance(rows, list):
        raise UpstreamError("Texas did not send rows of its open data")
    return rows


def is_new(permit: HotelPermit, first: date | None, last: date | None) -> bool:
    return (first is None or permit.starts >= first.isoformat()) and (
        last is None or permit.starts <= last.isoformat()
    )


# The gateway is the key and is not kept in the value, so both can be freed.
_SHARED: WeakKeyDictionary[HttpGateway, TexasHotels] = WeakKeyDictionary()


def texas_hotels(http: HttpGateway) -> TexasHotels:
    return _SHARED.setdefault(http, TexasHotels())
