"""Where towns, counties and ZIP codes are, to tell a list of a far town from one that may answer.

The data comes from the gazetteer of the US Census Bureau and, for the larger towns of Canada, from
GeoNames (CC BY 4.0). ``scripts/build_town_points.py`` makes it. A place that is not in it is
unknown, and unknown never means far.
"""

from __future__ import annotations

import json
import lzma
import math
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from importlib import resources
from typing import Literal

Nearness = Literal["inside", "near", "far", "unknown"]

# A place this close to a town is a neighbour. The distance counts from edge to edge.
NEIGHBOUR_MILES = 12.0
# A city also licenses firms that come from further away, such as contractors.
VISITOR_MILES = 40.0


@dataclass(frozen=True)
class Spot:
    """A place on the map with its reach in miles, as if every town were round."""

    lat: float
    lon: float
    reach: float

    def miles_to(self, other: Spot) -> float:
        up = (self.lat - other.lat) * 69.0
        across = (self.lon - other.lon) * 69.0 * math.cos(math.radians(self.lat + other.lat) / 2)
        return math.hypot(up, across) - self.reach - other.reach


@dataclass(frozen=True)
class Area:
    """What is known about a town, a county or a ZIP code."""

    spots: tuple[Spot, ...] = ()
    counties: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _State:
    towns: dict[str, Area]
    counties: dict[str, Area]


def _spot(lat: str, lon: str, reach: str) -> Spot:
    return Spot(int(lat) / 50, int(lon) / 50, int(reach) / 2)


@lru_cache(maxsize=1)
def _data() -> dict[str, dict[str, str]]:
    path = resources.files("pergamon.data").joinpath("town_points.json.xz")
    held: dict[str, dict[str, str]] = json.loads(lzma.decompress(path.read_bytes()))
    return held


@lru_cache(maxsize=80)
def _state(code: str) -> _State:
    """The towns and counties of one state, such as US-AZ."""
    listed = [item.split(",") for item in _data()["counties"].get(code, "").split(";") if item]
    names = [item[0] for item in listed]
    towns: dict[str, Area] = {}
    held: dict[str, list[Spot]] = {name: [] for name in names}
    for item in _data()["towns"].get(code, "").split(";"):
        if not item:
            continue
        called, lat, lon, reach, where = item.split(",")
        spot = _spot(lat, lon, reach)
        counties = frozenset(names[int(n)] for n in where.split(".") if n)
        for name in called.split("/"):
            other = towns.get(name, Area())
            # Two towns of one name are both meant, because nobody says which one.
            towns[name] = Area((*other.spots, spot), other.counties | counties)
        for county in counties:
            held[county].append(spot)
    counties_ = {
        # The towns of a county say more than its middle: some counties are as large as a state.
        item[0]: Area(tuple(held[item[0]]) or _middle(item), frozenset((item[0],)))
        for item in listed
    }
    return _State(towns, counties_)


def _middle(item: list[str]) -> tuple[Spot, ...]:
    return (_spot(*item[1:]),) if len(item) == 4 else ()


def town(state: str, name: str) -> Area | None:
    """A town by its folded name. ``state`` is US-AZ or CA-ON."""
    return _state(state).towns.get(name)


def county(state: str, name: str) -> Area | None:
    return _state(state).counties.get(name)


@lru_cache(maxsize=4096)
def zip_code(code: str) -> Area | None:
    """A US ZIP code. One without an area of its own, such as post boxes, is where the codes with
    the same first three digits are."""
    held = [item.split(",") for item in _data()["zips"].get(code[:3], "").split(";") if item]
    exact = [item for item in held if item[0] == code[3:5]]
    spots = tuple(_spot(*item[1:]) for item in exact or held)
    return Area(spots) if spots else None


def miles_apart(one: Iterable[Spot], other: Iterable[Spot]) -> float:
    others = tuple(other)
    return min((a.miles_to(b) for a in one for b in others), default=math.inf)
