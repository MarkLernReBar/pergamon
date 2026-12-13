"""Settlement, station and network lookups that failed on general wording, not on a name.

Every place here is unrelated to an evaluation example. The cases cover which gazetteer
feature classes count as a populated place, a request that asks where a named settlement
is without a coordinate word, a source named at the end of the question that is not the
subject, a country that qualifies a station name, and a city the map types as a state.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pergamon.intents import call
from pergamon.intents.locations import interpret
from pergamon.places import PlaceRoute, clauses, collect
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


def record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="place", title=title, facts=facts)


class StubRun:
    """Pages keyed by provider, language and query, so one lookup can answer in two ways."""

    def __init__(self, pages: dict[tuple[str, str, str], list[Record]]):
        self.pages = pages
        self.request = SimpleNamespace(limit=None)
        self.notes: list[tuple[str, bool]] = []
        self.remaining = 20
        self.calls: list[RecordCall] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        self.calls.append(item)
        key = (
            item.provider,
            str(item.options.get("language", "")),
            str(item.options.get("query", item.options.get("name", ""))),
        )
        return [Pick(0, row) for row in self.pages.get(key, [])][:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [await self.read(item, size) for item in items]


def settlement(name: str) -> PlaceRoute:
    return PlaceRoute(
        calls=[call("openmeteo", "geocoding.search", name=f"{name}, Zedland")],
        target=name,
        settlement=True,
        region="Zedland",
        region_codes=("ZL",),
    )


@pytest.mark.parametrize("kind", ["PPL", "PPLC", "PPLG", "PPLA3"])
async def test_a_populated_place_of_any_standing_answers_a_city_question(kind):
    found = record(
        "openmeteo:1", "Quillport", place_type=kind, country_code="ZL", address="Quill, Zedland"
    )
    run = StubRun({("openmeteo", "", "Quillport, Zedland"): [found]})
    rows = await collect(run, settlement("Quillport"))
    assert [row.key for row in rows] == ["openmeteo:1"]


@pytest.mark.parametrize("kind", ["PPLX", "PPLH", "AIRP"])
async def test_a_section_a_historical_place_or_an_airport_is_not_the_city(kind):
    found = record(
        "openmeteo:1", "Quillport", place_type=kind, country_code="ZL", address="Quill, Zedland"
    )
    run = StubRun({("openmeteo", "", "Quillport, Zedland"): [found]})
    assert await collect(run, settlement("Quillport")) == []
    assert any(incomplete for _, incomplete in run.notes)


def target_of(question: str) -> tuple[str | None, str, dict[str, object]]:
    route = interpret(question)
    assert isinstance(route, PlaceRoute), question
    first = route.calls[0]
    return route.target, first.provider, dict(first.options)


@pytest.mark.parametrize(
    ("question", "name"),
    [
        (
            "Which province of Canada contains the coastal town of Tofino, and where is it?",
            "Tofino",
        ),
        ("Which county contains the village of Ashby in England, and where is it?", "Ashby"),
    ],
)
def test_where_a_named_settlement_is_needs_no_coordinate_word(question, name):
    target, provider, _ = target_of(question)
    assert (target, provider) == (name, "openmeteo")


def test_a_question_that_asks_for_a_ranking_is_not_a_place_lookup():
    assert interpret("Which state contains the most rivers?") is None


@pytest.mark.parametrize(
    ("question", "station"),
    [
        ("What is the station number of Chur railway station in the Swiss transport feed?", "Chur"),
        ("Give the coordinates of the main railway station in Bern, Switzerland.", "Bern"),
        ("What is the UIC code of Sion railway station according to the SBB dataset?", "Sion"),
    ],
)
def test_the_station_is_the_place_named_not_the_feed_or_its_country(question, station):
    target, provider, options = target_of(question)
    assert (target, provider, options["query"]) == (station, "swiss-transport", station)


@pytest.mark.parametrize(
    ("question", "query"),
    [
        ("What is Lyon's bike-share network called in the CityBikes directory?", "Lyon"),
        ("Which bike-share scheme serves Vienna according to the CityBikes API?", "Vienna"),
    ],
)
def test_the_network_question_searches_the_city_not_the_directory(question, query):
    target, provider, options = target_of(question)
    assert (target, provider, options["query"]) == (query, "citybikes", query)


def map_place(title: str, key: str, kind: str) -> Record:
    return Record(
        id=f"photon:osm/relation/{key}",
        kind="place",
        title=title,
        identifiers={"osm_type": "R", "osm_id": key},
        facts={"place_type": kind, "country_code": "zl", "address": "Zedland"},
    )


def network_route() -> PlaceRoute:
    return PlaceRoute(
        calls=[call("citybikes", "networks.search", query="Harborville", country="ZL", limit=50)],
        alternatives=[call("photon", "places.search", query="Harborville, Zedland", limit=5)],
        target="Harborville",
        country_name="Zedland",
        fields=("city", "country"),
    )


async def test_a_city_typed_as_a_state_and_a_district_has_one_local_spelling():
    network = record(
        "citybikes:network:havnrad", "Havnrad", city="Havnby", country="ZL", latitude=1.0
    )
    run = StubRun(
        {
            ("photon", "en", "Harborville, Zedland"): [
                map_place("Harborville", "5", "state"),
                map_place("Harborville", "6", "district"),
            ],
            ("photon", "", "Harborville, Zedland"): [
                map_place("Havnby", "5", "state"),
                map_place("Havnby", "6", "district"),
            ],
            ("citybikes", "", "Havnby"): [network],
        }
    )
    rows = await collect(run, network_route())
    assert [row.key for row in rows] == ["citybikes:network:havnrad"]


async def test_same_named_state_and_city_prefer_the_settlement_for_the_spelling():
    network = record("citybikes:network:havnrad", "Havnrad", city="Havnby", country="ZL")
    run = StubRun(
        {
            ("photon", "en", "Harborville, Zedland"): [
                map_place("Harborville", "5", "state"),
                map_place("Harborville", "7", "city"),
            ],
            ("photon", "", "Harborville, Zedland"): [
                map_place("Havnland", "5", "state"),
                map_place("Havnby", "7", "city"),
            ],
            ("citybikes", "", "Havnby"): [network],
        }
    )
    assert [row.key for row in await collect(run, network_route())] == ["citybikes:network:havnrad"]


async def test_two_areas_with_the_name_and_different_local_spellings_stay_unresolved():
    run = StubRun(
        {
            ("photon", "en", "Harborville, Zedland"): [
                map_place("Harborville", "5", "state"),
                map_place("Harborville", "6", "district"),
            ],
            ("photon", "", "Harborville, Zedland"): [
                map_place("Havnland", "5", "state"),
                map_place("Havnby", "6", "district"),
            ],
        }
    )
    assert await collect(run, network_route()) == []
    assert any(incomplete for _, incomplete in run.notes)
    searched = {c.options["query"] for c in run.calls if c.provider == "citybikes"}
    assert not searched & {"Havnby", "Havnland"}


@pytest.mark.parametrize(
    "question",
    [
        "What are the coordinates of the St. Gallen railway station?",
        "Where is Mt. Pilatus Lodge?",
    ],
)
def test_an_abbreviation_dot_does_not_end_the_clause(question):
    assert len(clauses(question)) == 1


def test_a_sentence_that_ends_in_a_word_still_ends_the_clause():
    assert clauses("I stay in Lisbon. Which district is it in?") == [
        "I stay in Lisbon.",
        "Which district is it in",
    ]


@pytest.mark.parametrize(
    ("question", "station"),
    [
        (
            "What are the coordinates of the St. Margrethen railway station in Switzerland?",
            "St. Margrethen",
        ),
        ("Which code does the Vevey railway station in Vaud carry in the SBB feed?", "Vevey"),
    ],
)
def test_the_name_before_the_station_word_wins_over_the_region_after_it(question, station):
    target, provider, options = target_of(question)
    assert (target, provider, options["query"]) == (station, "swiss-transport", station)


async def test_shortened_local_prefix_keeps_the_mapped_city_and_country():
    matching = record("citybikes:network:port", "Port bikes", address="Cd Puerto, ZL")
    nearby = record("citybikes:network:hill", "Hill bikes", address="Cd Puerto Norte, ZL")
    abroad = record("citybikes:network:other", "Other bikes", address="Cd Puerto, CT")
    run = StubRun(
        {
            ("photon", "en", "Harborville, Zedland"): [map_place("Harborville", "8", "city")],
            ("photon", "", "Harborville, Zedland"): [map_place("Ciudad Puerto", "8", "city")],
            ("citybikes", "", "Cd Puerto"): [abroad, nearby, matching],
        }
    )
    assert [r.key for r in await collect(run, network_route())] == [matching.id]
