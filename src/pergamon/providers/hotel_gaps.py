"""Holes in the hotel lists of the chains, and OpenStreetMap as a second source for them.

A crawler reads some chains by state and gets at most 150 hotels a state, or no page for a state at
all. A list can so lack every hotel of a city and still look whole. A hole shows in three ways. Many
states stop at one same number, a large chain has far fewer hotels in a state than its size and the
hotels of the other chains there suggest, or a large brand has none in such a state. A chain under
1,000 hotels is compared with the number it states itself.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

from pydantic import JsonValue

from pergamon.banks import US_STATES
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.bulk_files import Memory
from pergamon.providers.hotel_search import MAP, HotelSearch, Listing, phone_digits

MAP_HOST = "nominatim.openstreetmap.org"
MAP_LICENSE = "OpenStreetMap data is under ODbL-1.0, https://www.openstreetmap.org/copyright."
_MAP_ROWS = 40  # The most the service gives.
_MAP_KINDS = frozenset(("hotel", "motel"))
_MAP_SECONDS = 1.1  # The service allows one request a second.

_CAPPED_STATES = 4
_LEAST_CAP = 50
_PAST_CAP = 1.2
# Only a chain with hotels in nearly every state can be compared with the others.
_LARGE_CHAIN = 1_000
_LEAST_EXPECTED = 10
_FEW = 0.3
_LARGE_BRAND = 300
_LEAST_OF_BRAND = 10

# What the smaller chains said of themselves in their press releases of 2026. Motel 6 counts
# Studio 6 and Canada.
_STATED = {
    "Motel 6": 1_600,
    "Red Roof": 700,
    "Extended Stay America": 650,
    "Drury": 150,
    "Omni": 50,
}
_SHORT = 0.8

Reason = Literal["short", "capped", "few", "no brand"]
_WHY: dict[Reason, str] = {
    "short": "far fewer hotels than the chain states",
    "capped": "the list stops at about this number in several states",
    "few": "far fewer than the size of the chain suggests",
    "no brand": "no hotel of these brands, which have hotels in most states",
}


@dataclass(frozen=True, slots=True)
class Gap:
    """A state where the list of one chain lacks hotels. Without a state it is the whole list."""

    chain: str
    state: str
    listed: int
    reason: Reason
    brands: tuple[str, ...] = ()

    def row(self) -> dict[str, JsonValue]:
        return {
            "chain": self.chain,
            "state": self.state or None,
            "hotels_listed": self.listed,
            "why": _WHY[self.reason],
            **({"brands": list(self.brands)} if self.brands else {}),
        }


def capped_states(states: Iterable[str]) -> frozenset[str]:
    """The states at or above a count that several share. A few states read in parts pass it.

    In a list without such a stop some states are far above any number that others share.
    """
    counts = Counter(states)
    shared = Counter(count for count in counts.values() if count >= _LEAST_CAP)
    cap = max((count for count, times in shared.items() if times >= _CAPPED_STATES), default=0)
    if not cap or max(counts.values()) > _PAST_CAP * cap:
        return frozenset()
    return frozenset(state for state, count in counts.items() if count >= cap)


def gaps(places: Iterable[tuple[str, str, str]], capped: Mapping[str, frozenset[str]]) -> list[Gap]:
    """The holes in all lists. ``places`` has the chain, brand and US state of every hotel."""
    known = sorted(set(US_STATES.values()))
    counts = Counter(place for place in places if place[2] in set(known))
    chains: defaultdict[str, Counter[str]] = defaultdict(Counter)
    brands: defaultdict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for (chain, brand, state), count in counts.items():
        chains[chain][state] += count
        brands[chain, brand][state] += count
    every: Counter[str] = sum(chains.values(), Counter())
    found = []
    for chain, states in chains.items():
        size, others = states.total(), every - states
        if size < _SHORT * _STATED.get(chain, 0):
            found.append(Gap(chain, "", size, "short"))
        elsewhere = others.total() or 1
        for state in known:
            share = others[state] / elsewhere
            missing = tuple(
                brand
                for (owner, brand), own in brands.items()
                if owner == chain
                and own.total() >= _LARGE_BRAND
                and not own[state]
                and own.total() * share >= _LEAST_OF_BRAND
            )
            few = size >= _LARGE_CHAIN and size * share >= max(
                _LEAST_EXPECTED, states[state] / _FEW
            )
            if state in capped.get(chain, ()):
                found.append(Gap(chain, state, states[state], "capped", missing))
            elif few:
                found.append(Gap(chain, state, states[state], "few", missing))
            elif missing:
                found.append(Gap(chain, state, states[state], "no brand", missing))
    return found


def _names(brands: Iterable[str]) -> str:
    return " or ".join(dict.fromkeys(brands))


def gap_notes(found: Sequence[Gap], state: str | None) -> list[str]:
    """One sentence for each chain."""
    notes = []
    for chain in dict.fromkeys(gap.chain for gap in found):
        own = [gap for gap in found if gap.chain == chain]
        if own[0].reason == "short":
            notes.append(
                f"The {chain} list has {own[0].listed:,} US hotels, and the chain stated about "
                f"{_STATED[chain]:,} in 2026, so many are missing in every state."
            )
            continue
        if state:
            one = own[0]
            why = {
                "short": "",
                "capped": f"It has {one.listed} there and stops at about that number in every "
                "large state.",
                "few": f"It has {one.listed} there, very few for its size.",
                "no brand": "",
            }[one.reason]
            if one.brands:
                why += f" It has no {_names(one.brands)} hotel there."
            lacks = "lacks" if one.reason == "capped" else "seems to lack"
            notes.append(
                f"The {chain} list {lacks} hotels in {state}. {why.strip()} Hotels of the "
                "chain that are not here can still exist."
            )
            continue
        for reason, what in (
            ("capped", "stops early in"),
            ("few", "has very few hotels for its size in"),
            ("no brand", f"has no {_names(b for gap in own for b in gap.brands)} hotel in"),
        ):
            if states := [gap.state for gap in own if gap.reason == reason]:
                notes.append(f"The {chain} list {what} {', '.join(states)}.")
    return notes


class OpenStreetMap:
    """Hotels of one place by name, from the public search of OpenStreetMap."""

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory(86_400)
        self._turn = asyncio.Lock()
        self._last = 0.0

    async def hotels(self, asked: HotelSearch) -> list[Listing]:
        """Volunteers write the map, so a hotel can be missing, renamed or closed there too."""
        what = asked.name or asked.brand or "hotel"
        where = {"city": asked.city, "state": asked.state, "postalcode": asked.zip_code}
        params = {"amenity": what} | {key: value for key, value in where.items() if value}

        async def build() -> list[Listing]:
            async with self._turn:
                await asyncio.sleep(max(0.0, self._last + _MAP_SECONDS - time.monotonic()))
                try:
                    result = await self._http.get(
                        f"https://{MAP_HOST}/search",
                        allowed_hosts=(MAP_HOST,),
                        params={
                            **params,
                            "countrycodes": "us",
                            "format": "jsonv2",
                            "addressdetails": 1,
                            "extratags": 1,
                            "limit": _MAP_ROWS,
                        },
                        timeout_seconds=20.0,
                    )
                finally:
                    self._last = time.monotonic()
            ensure_success(result, provider=MAP)
            rows = cast(Any, result.json())
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise UpstreamError(f"{MAP} sent no readable list of places")
            return [_listing(row) for row in rows if row.get("type") in _MAP_KINDS]

        return await self._memory.remember(repr(sorted(params.items())), build)


def _listing(row: dict[str, Any]) -> Listing:
    address, tags = row.get("address") or {}, row.get("extratags") or {}
    code = str(address.get("ISO3166-2-lvl4") or "").removeprefix("US-")
    rooms = str(tags.get("rooms") or "")
    town = next((address[k] for k in ("city", "town", "village", "hamlet") if address.get(k)), "")
    return Listing(
        source=MAP,
        source_url=f"https://www.openstreetmap.org/{row.get('osm_type')}/{row.get('osm_id')}",
        as_of=None,
        name=str(row.get("name") or "name not stated"),
        street=" ".join(str(address[k]) for k in ("house_number", "road") if address.get(k)),
        city=str(town),
        state=code or US_STATES.get(str(address.get("state") or "").casefold(), ""),
        zip=str(address.get("postcode") or ""),
        phone=phone_digits(str(tags.get("phone") or tags.get("contact:phone") or "").split(";")[0]),
        rooms=int(rooms) if rooms.isascii() and rooms.isdigit() and int(rooms) else None,
        kind=str(row["type"]),
        website=str(tags.get("website") or tags.get("contact:website") or ""),
    )
