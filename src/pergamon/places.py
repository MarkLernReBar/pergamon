"""Post-lookup selection: keep the records that name the place the question asked for.

Directories answer a free-text query with everything that mentions it. The question
still names one place, one station or one network, so the runner filters the returned
records before they become cited rows, and reports incompleteness instead of padding.
"""

from __future__ import annotations

import re
import unicodedata

from pydantic import Field

from pergamon.intents import Route
from pergamon.questions import Link, Row
from pergamon.run import Pick, Run

# Geocoders answer with one best match; station and network directories list matches.
_GEOCODER = frozenset({"places.search", "places.reverse", "geocoding.search"})
_SETTLEMENT = frozenset(
    {
        "city",
        "town",
        "village",
        "hamlet",
        "suburb",
        "district",
        "locality",
        "municipality",
        "county",
        "state",
        "province",
        "region",
        "country",
    }
)


class PlaceRoute(Route):
    """A place lookup plus the request the returned records must still satisfy."""

    target: str = Field(min_length=1)
    region: str | None = None


def _flat(text: str) -> str:
    words = re.findall(r"\w+", unicodedata.normalize("NFKD", text).casefold())
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def _text(pick: Pick) -> str:
    record = pick.record
    values = [record.title, *(record.facts.get(key) for key in ("name", "city", "address"))]
    return " " + " ".join(_flat(value) for value in values if isinstance(value, str)) + " "


def _matches(route: PlaceRoute, records: list[Pick]) -> tuple[list[Pick], list[Pick]]:
    """Split records into exact name matches and records that mention the target."""
    target = _flat(route.target)
    region = _flat(route.region) if route.region else ""
    exact: list[Pick] = []
    loose: list[Pick] = []
    for pick in records:
        text = _text(pick)
        if region and f" {region} " not in text:
            continue
        if f" {target} " in text:
            if _flat(pick.record.title) == target:
                exact.append(pick)
            else:
                loose.append(pick)
    return exact, loose


def _settled(pick: Pick) -> bool:
    kind = pick.record.facts.get("place_type")
    if not isinstance(kind, str):
        return False
    return kind.startswith("PPL") or kind.casefold() in _SETTLEMENT


def _preferred(route: PlaceRoute, picks: list[Pick]) -> list[Pick]:
    capabilities = {c.capability for c in route.calls}
    if capabilities & {"places.reverse"}:
        return picks[:1]
    if capabilities & _GEOCODER:
        settled = [pick for pick in picks if _settled(pick)]
        return (settled or picks)[:1]
    return picks


async def _city_reference(run: Run, route: PlaceRoute, primary: Pick) -> Row:
    """Compare named municipal points independently of weather grid coordinates."""
    row = primary.row()
    if (
        not route.region
        or not route.alternatives
        or route.calls[0].capability != "geocoding.search"
        or route.alternatives[0].provider != "photon"
        or not primary.record.id.startswith("openmeteo:")
        or _flat(primary.record.title) != _flat(route.target)
        or not _settled(primary)
        or not run.remaining
    ):
        return row
    alternate = route.alternatives[0]
    points = await run.read(
        alternate.model_copy(update={"options": {**alternate.options, "language": "en"}}), 5
    )
    exact, _ = _matches(route, points)
    cities = [p for p in exact if p.record.facts.get("place_type") in ("city", "town", "village")]
    if len(cities) != 1:
        run.note("A second gazetteer did not give a unique municipal point for this name.")
        return row
    other = cities[0].row()
    names = ("title", "address", "latitude", "longitude")
    if not all(k in row.fields and k in other.fields for k in names):
        return row
    row.fields.update({"map_" + k: v for k, v in other.fields.items()})
    row.links["map_point"] = Link(
        status="unresolved",
        reason="Same place name and region. The gazetteers use different reference points "
        "and share no registry identifier.",
        fields=[*names, *["map_" + name for name in names]],
    )
    run.note(
        "The map point is a separate reference for this place name. "
        "Neither point represents an exact building address."
    )
    return row


async def collect(run: Run, route: Route) -> list[Row]:
    """Read the route's calls, then keep only records that name the requested place."""
    if not isinstance(route, PlaceRoute):
        raise TypeError("collect() needs a PlaceRoute")
    size = min(route.limit or run.request.limit or 10, run.request.limit or 200)
    if len(route.calls) == 1:
        groups = [await run.read(route.calls[0], size)]
    else:
        groups = await run.read_many(route.calls, size)
    if not any(groups) and route.alternatives:
        for substitute in route.alternatives:
            alternate = await run.read(substitute, size)
            if alternate:
                run.note(
                    "The primary lookup had no usable records. "
                    f"Results came from {substitute.provider}."
                )
                groups = [alternate]
                break
    if any(groups) and not all(groups):
        run.note("Some requested sources returned no records.", incomplete=True)
    records: list[Pick] = []
    seen: set[str] = set()
    for group in groups:
        for pick in group:
            if pick.record.id not in seen:
                seen.add(pick.record.id)
                records.append(pick)
    exact, loose = _matches(route, records)
    if not exact and not loose:
        run.note(
            f"No returned record names {route.target!r}. "
            "The source may list the place under a different name.",
            incomplete=True,
        )
        return []
    selected = exact + loose if not route.unique else (exact or loose)
    if route.unique and len(selected) > 1:
        run.note("Several places match this name. Supply the state or region.", incomplete=True)
        candidates = [pick.row() for pick in selected]
        for row in candidates:
            for fact in row.fields.values():
                fact.confidence = "candidate"
        return candidates
    preferred = _preferred(route, selected)
    if len(preferred) == 1:
        return [await _city_reference(run, route, preferred[0])]
    return [pick.row() for pick in preferred]
