"""Routing for natural events, space, severe alerts and coastal station lookup.

Executable calls to providers already in this tree are validated by the real
registry. The USGS, NWS, Launch Library and wheretheiss adapters are catalogued
but not built here, so their emitted options are checked against the published
capability contracts: minimum magnitude 0-10, one two-letter NWS area, launch
limits 1-100, and the fixed ISS NORAD id. Nothing contacts the network.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route, call
from pergamon.intents.environment import CoopsStationFollowUp, EnvironmentRoute, interpret
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

PLANNED = {
    ("usgs", "earthquakes.search"): {"start_time", "end_time", "min_magnitude", "limit"},
    ("nws", "alerts.active"): {"area", "event"},
    ("launchlibrary", "launches.upcoming"): {"limit", "offset"},
    ("wheretheiss", "satellites.get"): {"id"},
}


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def _route(question: str) -> Route:
    route = interpret(question)
    assert isinstance(route, Route), question
    return route


def _only(route: Route):
    assert len(route.calls) == 1
    return route.calls[0]


def _planned(item) -> None:
    options = item.options
    assert (item.provider, item.capability) in PLANNED
    assert set(options) <= PLANNED[(item.provider, item.capability)]
    if item.provider == "usgs":
        assert 1 <= options["limit"] <= 100
        assert 0 <= options.get("min_magnitude", 1) <= 10
        for key in ("start_time", "end_time"):
            if key in options:
                assert isinstance(options[key], str) and len(options[key]) >= 4
    elif item.provider == "nws":
        assert re.fullmatch(r"[A-Z]{2}", options["area"])
        assert isinstance(options.get("event", "x"), str)
    elif item.provider == "launchlibrary":
        assert 1 <= options["limit"] <= 100 and options.get("offset", 0) >= 0
    elif item.provider == "wheretheiss":
        assert options["id"] == 25544


def _validated(registry: ProviderRegistry, route: Route) -> Route:
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    known = {adapter.provider_id for adapter in registry.all()}
    for item in (*route.calls, *route.alternatives):
        if item.provider in known:
            registry.validate(item)
        else:
            _planned(item)
    return route


@pytest.mark.parametrize(
    ("question", "minimum", "limit", "start"),
    [
        ("Earthquakes magnitude 5 or higher in the past 7 days", 5.0, 20, None),
        ("M6.5+ earthquakes this week", 6.5, 20, None),
        ("earthquakes of magnitude 6.1 in the last 3 hours", 6.1, 20, None),
        ("latest earthquakes", None, 20, None),
        ("top 5 earthquakes of 2024", None, 5, "2024-01-01T00:00:00"),
        ("show me 10 earthquakes today", None, 10, "today"),
    ],
)
def test_earthquake_time_and_magnitude_filters(registry, question, minimum, limit, start) -> None:
    before = datetime.now(UTC).date()
    route = _validated(registry, _route(question))
    after = datetime.now(UTC).date()
    item = _only(route)
    assert (item.provider, item.capability) == ("usgs", "earthquakes.search")
    assert item.options["limit"] == limit
    if minimum is None:
        assert "min_magnitude" not in item.options
    else:
        assert item.options["min_magnitude"] == minimum
    if start is None:
        assert "start_time" in item.options or "this week" not in question
    elif start == "today":
        assert item.options["start_time"] in {f"{day}T00:00:00" for day in (before, after)}
        assert "UTC" in route.scope
    else:
        assert item.options["start_time"].startswith(start)
    assert route.kind == "lookup" and route.scope


def test_reversed_dates_are_refused_not_ignored(registry) -> None:
    route = _validated(registry, _route("earthquakes from 2024-06-01 to 2024-05-01"))
    assert route.calls == [] and "before the start" in (route.clarify or "")


def test_explicit_earthquake_year_is_a_closed_window(registry) -> None:
    route = _validated(registry, _route("earthquakes in 2024"))
    options = _only(route).options
    assert options["start_time"] == "2024-01-01T00:00:00"
    assert options["end_time"] == "2024-12-31T23:59:59"


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        ("earthquakes between magnitude 3 and 5", "upper magnitude"),
        ("top 5 strongest earthquakes of 2024", "sorting by magnitude"),
        ("earthquakes near Tokyo today", "geographic filtering"),
        ("earthquakes in California", "geographic filtering"),
    ],
)
def test_earthquake_limits_are_named(registry, question, fragment) -> None:
    route = _validated(registry, _route(question))
    assert route.calls == [] and route.clarify is None
    assert fragment in (route.unsupported or "")
    assert "USGS" in route.scope


def test_impossible_earthquake_magnitude_asks_for_a_real_value() -> None:
    route = _route("earthquakes of magnitude 10.5")
    assert route.calls == [] and "between 0 and 10" in (route.clarify or "")


def test_eonet_current_and_recent_events(registry) -> None:
    current = _only(_validated(registry, _route("current wildfires")))
    assert (current.provider, current.capability) == ("eonet", "events.list")
    assert current.options["category"] == "wildfires"
    assert current.options["status"] == "open" and "days" not in current.options

    recent = _only(_validated(registry, _route("wildfires in the past 30 days")))
    assert recent.options["category"] == "wildfires"
    assert recent.options["status"] == "all" and recent.options["days"] == 30

    everything = _only(_validated(registry, _route("recent natural events")))
    assert "category" not in everything.options
    assert everything.options["days"] == 30


def test_eonet_multiple_categories_become_separate_calls(registry) -> None:
    route = _validated(registry, _route("volcanoes and floods this week"))
    assert {item.options["category"] for item in route.calls} == {"volcanoes", "floods"}
    assert all(item.provider == "eonet" for item in route.calls)


@pytest.mark.parametrize(
    "question",
    [
        "volcanic eruptions in the last 2 years",
        "wildfires in California",
    ],
)
def test_eonet_bounds_are_reported(registry, question) -> None:
    route = _validated(registry, _route(question))
    assert route.calls == [] and route.unsupported


@pytest.mark.parametrize(
    "question",
    ["hurricane forecast", "wildfire outlook", "earthquakes this week"],
)
def test_eonet_leaves_forecasts_and_earthquakes_alone(question) -> None:
    route = interpret(question)
    if question == "earthquakes this week":
        assert _only(route).provider == "usgs"
    else:
        assert route is None


def test_tide_station_by_place_declares_geocoding_follow_up(registry) -> None:
    route = _validated(registry, _route("tide stations near Boston"))
    assert isinstance(route, EnvironmentRoute)
    assert route.kind == "related" and route.place_query == "Boston"
    item = _only(route)
    assert (item.provider, item.capability) == ("photon", "places.search")
    assert item.options == {"query": "Boston", "limit": 1}
    search = route.station_search
    assert search is not None
    assert search.radius_km == 150 and search.limit == 10
    assert search.latitude_from == "place.latitude"
    assert search.longitude_from == "place.longitude"
    assert search.require_coordinates is True


def test_tide_station_by_coordinates_is_one_validated_call(registry) -> None:
    route = _validated(registry, _route("NOAA water level stations within 50 miles of 40.7, -74.0"))
    item = _only(route)
    assert (item.provider, item.capability) == ("noaa-coops", "stations.list")
    assert item.options == {
        "latitude": 40.7,
        "longitude": -74.0,
        "radius_km": 80,
        "station_type": "waterlevels",
        "limit": 10,
    }
    assert route.kind == "lookup"


def test_tide_station_by_name_says_it_is_not_nearest(registry) -> None:
    route = _validated(registry, _route("tide station named Boston?"))
    item = _only(route)
    assert item.options["name_contains"] == "Boston"
    assert "name match, not nearest" in route.scope


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("tide stations in Florida", "coastal city"),
        ("tide stations near me", "coastal city"),
    ],
)
def test_tide_place_requests_missing_real_coordinates_ask(registry, question, expected) -> None:
    route = _validated(registry, _route(question))
    assert route.calls == [] and expected in (route.clarify or "")


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        ("tide table for Boston", "predictions"),
        ("tide gauge 8443970", "station id"),
    ],
)
def test_tide_unsupported_needs_are_named(registry, question, fragment) -> None:
    route = _validated(registry, _route(question))
    assert route.calls == [] and fragment in (route.unsupported or "")


@pytest.mark.parametrize("question", ["red tide forecast", "tide pods"])
def test_tide_words_in_other_senses_are_ignored(question) -> None:
    assert interpret(question) is None


def test_station_follow_up_requires_a_related_route() -> None:
    with pytest.raises(ValidationError):
        EnvironmentRoute(
            calls=[call("photon", "places.search", query="Boston", limit=1)],
            kind="lookup",
            place_query="Boston",
            station_search=CoopsStationFollowUp(radius_km=150, limit=10),
        )


@pytest.mark.parametrize(
    "question",
    ["where is the ISS right now", "ISS current coordinates", "track the ISS"],
)
def test_iss_position_is_the_current_fixed_object(registry, question) -> None:
    route = _validated(registry, _route(question))
    item = _only(route)
    assert (item.provider, item.capability) == ("wheretheiss", "satellites.get")
    assert item.options == {"id": 25544}


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        ("where was the ISS yesterday", "past positions"),
        ("ISS crew names", "crew"),
        ("next ISS pass over Chicago", "visibility passes"),
    ],
)
def test_iss_scope_is_current_position_only(registry, question, fragment) -> None:
    route = _validated(registry, _route(question))
    assert route.calls == [] and fragment in (route.unsupported or "")


@pytest.mark.parametrize(
    ("question", "limit"),
    [
        ("When is the next rocket launch?", 1),
        ("list 5 upcoming launches", 5),
        ("upcoming rocket launches", 10),
    ],
)
def test_launches_are_scheduled_and_bounded(registry, question, limit) -> None:
    route = _validated(registry, _route(question))
    item = _only(route)
    assert (item.provider, item.capability) == ("launchlibrary", "launches.upcoming")
    assert item.options["limit"] == limit


@pytest.mark.parametrize(
    ("question", "fragment"),
    [
        ("next SpaceX launch", "cannot filter by agency"),
        ("rocket launches from Vandenberg", "cannot filter by agency"),
        ("missile launch schedule", "Weapons"),
        ("last rocket launch", "Only scheduled upcoming"),
    ],
)
def test_launch_scope_is_honest(registry, question, fragment) -> None:
    route = _validated(registry, _route(question))
    assert route.calls == [] and fragment in (route.unsupported or "")


def test_product_launch_is_not_a_rocket_launch() -> None:
    assert interpret("product launch event next week") is None


@pytest.mark.parametrize(
    ("question", "area", "event"),
    [
        ("severe thunderstorm warnings in Texas", "TX", "Severe Thunderstorm Warning"),
        ("tornado warning for Oklahoma", "OK", "Tornado Warning"),
        ("flood warnings in Louisiana", "LA", "Flood Warning"),
        ("weather alerts in California", "CA", None),
    ],
)
def test_nws_alerts_by_state(registry, question, area, event) -> None:
    route = _validated(registry, _route(question))
    item = _only(route)
    assert (item.provider, item.capability) == ("nws", "alerts.active")
    assert item.options["area"] == area
    assert item.options.get("event") == event
    assert route.kind == "weather"


def test_nws_needs_a_state_and_leaves_forecasts_alone(registry) -> None:
    route = _validated(registry, _route("severe weather warnings"))
    assert route.calls == [] and "US state" in (route.clarify or "")
    assert interpret("weather forecast for Texas tomorrow") is None
    assert interpret("tornado in Texas last year") is None


@pytest.mark.parametrize(
    "question",
    [
        "zip code for Boston",
        "used car recalls in Ohio",
        "latest SEC filings for Apple",
        "weather in Chicago tomorrow",
        "stock price of Tesla",
        "who is the CEO of Apple",
    ],
)
def test_unrelated_questions_return_none(question) -> None:
    assert interpret(question) is None


def test_weapons_and_individual_tracking_are_refused() -> None:
    weapons = _route("military satellite tracking")
    assert weapons.calls == [] and "Weapons" in (weapons.unsupported or "")
    person = _route("track astronaut Suni Williams")
    assert person.calls == [] and "individual people" in (person.unsupported or "")
