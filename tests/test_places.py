from __future__ import annotations

from types import SimpleNamespace

import pytest

from pergamon.intents import Route, call
from pergamon.places import PlaceRoute, collect
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


def record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="place", title=title, facts=facts)


class StubRun:
    """Just enough of Run for selection tests: paged reads and coverage notes."""

    def __init__(self, pages: dict[tuple[str, str], list[Record]], limit: int | None = None):
        self.pages = pages
        self.request = SimpleNamespace(limit=limit)
        self.notes: list[tuple[str, bool]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    def _page(self, item: RecordCall) -> list[Pick]:
        return [Pick(0, row) for row in self.pages.get((item.provider, item.capability), [])]

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        return self._page(item)[:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [self._page(item)[:size] for item in items]


def route(capability: str, *, provider: str = "openmeteo", **extra: object) -> PlaceRoute:
    return PlaceRoute(
        calls=[call(provider, capability)],
        target=str(extra.pop("target", "Springfield")),
        region=extra.pop("region", None),
        **extra,
    )


async def test_region_qualifier_filters_records():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("a", "Heidelberg", address="Baden-Wurttemberg, Germany", place_type="city"),
                record("b", "Heidelberg", address="Gauteng, South Africa", place_type="city"),
            ]
        }
    )
    selection = route("places.search", provider="photon", target="Heidelberg", region="Germany")
    rows = await collect(run, selection)
    assert [row.key for row in rows] == ["a"]


async def test_geocoder_prefers_the_populated_place():
    run = StubRun(
        {
            ("openmeteo", "geocoding.search"): [
                record("peak", "Springfield", address="Illinois, United States",
                       place_type="MT"),
                record("city", "Springfield", address="Illinois, United States",
                       place_type="PPLA2"),
            ]
        }
    )
    rows = await collect(run, route("geocoding.search", region="United States"))
    assert [row.key for row in rows] == ["city"]


async def test_station_named_exactly_wins_over_nearby_stops():
    run = StubRun(
        {
            ("swiss-transport", "locations.search"): [
                record("luzern", "Luzern", place_type="station"),
                record("luzern-bahnhof", "Luzern, Bahnhof", place_type="station"),
                record("luzern-matthof", "Luzern, Matthof", place_type="station"),
            ]
        }
    )
    route_ = route("locations.search", provider="swiss-transport", target="Luzern", unique=True)
    rows = await collect(run, route_)
    assert [row.key for row in rows] == ["luzern"]


async def test_every_network_listed_for_the_city_is_kept():
    run = StubRun(
        {
            ("citybikes", "networks.search"): [
                record("a", "Sprottenflotte", address="Kiel, DE", place_type="bike_share_network"),
                record("b", "Kiel Bike", address="Kiel, DE", place_type="bike_share_network"),
                record("c", "Citi Bike", address="New York, NY, US",
                       place_type="bike_share_network"),
            ]
        }
    )
    rows = await collect(run, route("networks.search", provider="citybikes", target="Kiel"))
    assert [row.key for row in rows] == ["a", "b"]


async def test_a_place_that_no_record_names_is_reported_as_incomplete():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("x", "Springfield", address="Oregon, United States", place_type="city")
            ]
        }
    )
    rows = await collect(run, route("places.search", provider="photon", target="Atlantis"))
    assert rows == []
    assert run.notes and run.notes[-1][1] is True and "Atlantis" in run.notes[-1][0]


async def test_alternative_provider_supplies_the_records_when_the_primary_is_empty():
    run = StubRun(
        {
            ("openmeteo", "geocoding.search"): [
                record("x", "Springfield", address="Oregon, United States", place_type="PPL")
            ]
        }
    )
    route_ = PlaceRoute(
        calls=[call("photon", "places.search", query="Springfield")],
        alternatives=[call("openmeteo", "geocoding.search", name="Springfield")],
        target="Springfield",
    )
    rows = await collect(run, route_)
    assert [row.key for row in rows] == ["x"]
    assert any("openmeteo" in message for message, _ in run.notes)


async def test_several_distinct_matches_for_a_unique_name_are_candidates():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("a", "Springfield", address="Illinois, United States", place_type="city"),
                record("b", "Springfield", address="Oregon, United States", place_type="city"),
            ]
        }
    )
    route_ = route("places.search", provider="photon", unique=True)
    rows = await collect(run, route_)
    assert [row.key for row in rows] == ["a", "b"]
    assert all(
        fact.confidence == "candidate" for row in rows for fact in row.fields.values()
    )


async def test_collect_refuses_a_plain_route():
    with pytest.raises(TypeError):
        await collect(StubRun({}), Route(calls=[call("photon", "places.search")]))


async def test_coordinates_preserve_two_gazetteer_points_without_claiming_an_id_join():
    town = dict(address="Illinois, United States", latitude=39.8, longitude=-89.65)
    run = StubRun({
        ("openmeteo", "geocoding.search"): [
            record("openmeteo:a", "Springfield", place_type="PPLA", **town),
        ],
        ("photon", "places.search"): [
            record("photon:b", "Springfield", place_type="city", **{**town, "latitude":39.79}),
            record("photon:c", "Springfield", place_type="house", **town),
        ],
    })
    run.remaining = 1
    selection = route("geocoding.search", region="Illinois",
                      alternatives=[call("photon","places.search", query="Springfield, Illinois")])
    (row,) = await collect(run, selection)
    assert row.fields["latitude"].value == 39.8
    assert row.fields["map_latitude"].value == 39.79
    assert row.fields["map_latitude"].record_id == "photon:b"
    assert row.links["map_point"].status == "unresolved"
    run.remaining = 0
    (limited,) = await collect(run, selection)
    assert "map_latitude" not in limited.fields


@pytest.mark.parametrize("english_type", ["R", "N"])
async def test_translated_town_requires_same_object_type_and_number(english_type):
    class Translated(StubRun):
        remaining = 3

        async def read(self, item, size=10, **kwargs):
            translated = item.options.get("language") == "en"
            town = record("photon:region/20", "Kobe" if translated else "神戸市", place_type="city")
            town.identifiers = {"osm_id": "20", "osm_type": english_type if translated else "R"}
            return [
                Pick(0, record("photon:w/1", "Kobe River", place_type="river")),
                Pick(int(translated), town),
            ]

    query = route("places.search", provider="photon", target="Kobe", settlement=True)
    rows = await collect(Translated({}), query)
    if english_type == "N":
        assert not rows
    else:
        assert rows[0].fields["title"].value == "神戸市"
        assert rows[0].fields["english_title"].source == 1
        assert rows[0].links["translation"].status == "match"
