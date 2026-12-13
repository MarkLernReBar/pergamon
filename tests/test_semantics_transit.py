"""Station, network and city names in questions that carry other context.

A proper noun after a station or network request names the record. A timetable, feed or
system word, a leading contraction, a trailing word like "called", or a state spelled out
must not replace it, and a lookup that confirms no name returns no record.
"""

from __future__ import annotations

import pytest
from test_geo_dialogue import StubRun

from pergamon.intents import call
from pergamon.intents.locations import interpret
from pergamon.places import PlaceRoute, collect
from pergamon.research import Record


def only_call(question: str) -> tuple[str, dict[str, object], PlaceRoute]:
    route = interpret(question)
    assert isinstance(route, PlaceRoute) and len(route.calls) == 1
    item = route.calls[0]
    return item.provider, dict(item.options), route


def test_a_station_after_for_beats_the_timetable_named_before_it():
    provider, options, _ = only_call(
        "What station ID does the Swiss federal timetable use for Olten?"
    )
    assert (provider, options["query"]) == ("swiss-transport", "Olten")


@pytest.mark.parametrize(
    ("question", "query"),
    [
        ("What is the bike-share scheme in Lyon, France called?", "Lyon"),
        ("What is the bike-share network in Denver, Colorado called?", "Denver, CO"),
        ("Which public bike-share system serves Portland, Oregon?", "Portland, OR"),
    ],
)
def test_a_bike_share_city_drops_trailing_words_and_spells_the_state_as_the_directory_does(
    question, query
):
    provider, options, route = only_call(question)
    assert provider == "citybikes" and options["query"] == query
    assert route.target == query


@pytest.mark.parametrize("opening", ["I'm", "We’re", "I've"])
def test_a_leading_contraction_is_not_a_city(opening):
    _, options, _ = only_call(
        f"{opening} visiting Seville in Spain. Which bike-share system can I use there?"
    )
    assert options["query"] == "Seville" and options["country"] == "ES"


def test_a_plain_bike_share_question_about_london_is_not_a_tube_question():
    provider, options, _ = only_call("What is the bike-share scheme in London, UK, called?")
    assert (provider, options["query"]) == ("citybikes", "London")
    tube = interpret("Which London Tube lines are running?")
    assert tube is not None and tube.calls[0].provider == "tfl"
    docks = interpret("Which Santander Cycles docking points are near Waterloo?")
    assert docks is not None and docks.calls[0].capability == "bikepoints.search"


def test_map_coordinates_ask_the_geocoder_but_the_map_itself_stays_the_map():
    provider, _, _ = only_call("I need approximate map coordinates for Yerevan, Armenia.")
    assert provider == "openmeteo"
    provider, _, _ = only_call("Show Springfield, Illinois on the map.")
    assert provider == "photon"


def record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="place", title=title, facts=facts)


def native_route() -> PlaceRoute:
    return PlaceRoute(
        calls=[call("photon", "places.search", query="Yerevan, Armenia")],
        alternatives=[call("openmeteo", "geocoding.search", name="Yerevan, Armenia", count=10)],
        target="Yerevan",
        region="Armenia",
        region_codes=("AM",),
    )


async def test_a_map_index_with_only_local_script_names_falls_to_the_geocoder():
    run = StubRun(
        {
            ("photon", "places.search"): [
                record("p", "Երևան", address="Հայաստան", country="Հայաստան")
            ],
            ("openmeteo", "geocoding.search"): [
                record("g", "Yerevan", address="Yerevan, Armenia", country_code="AM",
                       place_type="PPLC", latitude=40.18, longitude=44.51)
            ],
        }
    )
    rows = await collect(run, native_route())
    assert [row.key for row in rows] == ["g"]


async def test_no_record_that_names_the_city_returns_nothing():
    run = StubRun(
        {
            ("photon", "places.search"): [record("p", "Երևան", address="Հայաստան")],
            ("openmeteo", "geocoding.search"): [
                record("g", "Gyumri", address="Shirak, Armenia", country_code="AM")
            ],
        }
    )
    assert await collect(run, native_route()) == []
    assert any(incomplete for _, incomplete in run.notes)
