"""Place subjects stated with an auxiliary verb, a possessive or an appositive.

A customer question names its place and then keeps talking: "does X, Y sit at?",
"X's main station", "X, the main station in Y, at". The name is the subject; the
words after it are the predicate or a description. These tests keep that reading
generic, keep a stated country as the qualifier, and refuse to search leftovers.
"""

from __future__ import annotations

import asyncio

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intent import interpret as plan
from pergamon.intents import Route
from pergamon.intents.locations import interpret
from pergamon.places import PlaceRoute
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

# Words that belong to the question's predicate, never to the place it names.
_LEFTOVER = ("have", "has", "does", "did", "sit", "sits", "running", "operating", "entry", "'s")


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def checked(registry: ProviderRegistry, route: Route) -> Route:
    assert route is not None
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    for item in [*route.calls, *route.alternatives]:
        registry.validate(
            ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
        )
    for item in route.calls:
        for value in item.options.values():
            if isinstance(value, str):
                words = value.casefold()
                for word in _LEFTOVER:
                    assert word not in words.split(), (word, item)
    return route


def only(route: Route):
    assert len(route.calls) == 1
    return route.calls[0]


@pytest.mark.parametrize(
    ("question", "target", "region"),
    [
        ("What latitude and longitude does Ghent, Belgium sit at?", "Ghent", "Belgium"),
        ("What are the coordinates of Cambridge, New Zealand, at?", "Cambridge", "New Zealand"),
        (
            "What latitude and longitude does Cambridge, New Zealand lie at?",
            "Cambridge",
            "New Zealand",
        ),
    ],
)
def test_coordinates_for_a_named_settlement_use_the_geocoder(registry, question, target, region):
    route = checked(registry, interpret(question))
    assert isinstance(route, PlaceRoute) and route.target == target and route.region == region
    call = only(route)
    assert (call.provider, call.capability) == ("openmeteo", "geocoding.search")
    assert call.options["name"] == f"{target}, {region}"
    assert route.alternatives and route.alternatives[0].provider == "photon"


@pytest.mark.parametrize(
    ("question", "country", "code"),
    [
        ("Which town is served by postcode 1700 in Switzerland?", "CH", "1700"),
        ("Which place uses the postal code 1800 in Belgium?", "BE", "1800"),
        ("What town does postcode 2000 cover in Australia?", "AU", "2000"),
    ],
)
def test_labeled_postal_code_can_look_like_a_year(registry, question, country, code):
    route = checked(registry, interpret(question))
    item = only(route)
    assert item.capability == "postal.lookup"
    assert item.options == {"country": country, "postal_code": code}


def test_a_trailing_preposition_is_not_part_of_the_name(registry):
    route = checked(
        registry, interpret("What latitude and longitude does Toulouse, France sit at?")
    )
    assert only(route).options["name"] == "Toulouse, France"


@pytest.mark.parametrize(
    ("question", "station"),
    [
        ("What latitude and longitude is Thun, the main railway station in Thun, at?", "Thun"),
        ("What are the coordinates of Aarau's main railway station?", "Aarau"),
        ("Give me the coordinates of Chur's railway station.", "Chur"),
    ],
)
def test_station_names_stop_before_the_possessive_and_the_appositive(registry, question, station):
    route = checked(registry, interpret(question))
    assert isinstance(route, PlaceRoute) and route.target == station
    call = only(route)
    assert (call.provider, call.capability) == ("swiss-transport", "locations.search")
    assert call.options["query"] == station


@pytest.mark.parametrize(
    ("question", "city", "country"),
    [
        (
            "Does Ghent in Belgium have a public bike-share system running, and what is the "
            "network called?",
            "Ghent",
            "BE",
        ),
        ("Does Bruges have a public bicycle-sharing scheme?", "Bruges", None),
    ],
)
def test_bike_share_subject_stops_before_the_predicate(registry, question, city, country):
    route = checked(registry, interpret(question))
    call = only(route)
    assert (call.provider, call.capability) == ("citybikes", "networks.search")
    assert call.options["query"] == city
    assert call.options.get("country") == country
    assert route.target == city


@pytest.mark.parametrize(
    "question",
    [
        "Kraftwerk, the German group formed in the 1970s, has an entry in the open music "
        "encyclopedia. What permanent artist identifier does it carry?",
        "What ZIP code was printed on the sleeve in the 1970s?",
        "Which postal code covers the studio from the 1980's?",
        "Which postal code was used between 1970 and 1979?",
    ],
)
def test_a_decade_or_year_is_not_read_as_a_postal_code(registry, question):
    route = interpret(question)
    if route is not None:
        checked(registry, route)
        assert not any(c.capability == "postal.lookup" for c in route.calls)
        assert not any(c.provider == "zippopotam" for c in route.calls)


@pytest.mark.parametrize(
    "question",
    [
        "What latitude and longitude does it sit at?",
        "Does the city in Germany have a public bike-share system running?",
    ],
)
def test_a_subject_that_is_not_a_name_stops_instead_of_searching_filler(registry, question):
    route = interpret(question)
    if route is not None:
        checked(registry, route)
        assert not route.calls


@pytest.mark.parametrize(
    ("question", "provider", "capability"),
    [
        (
            "What latitude and longitude does Ghent, Belgium sit at?",
            "openmeteo",
            "geocoding.search",
        ),
        (
            "What latitude and longitude is Thun, the main railway station in Thun, at?",
            "swiss-transport",
            "locations.search",
        ),
        (
            "Does Ghent in Belgium have a public bike-share system running?",
            "citybikes",
            "networks.search",
        ),
    ],
)
def test_the_planner_keeps_the_same_routes(registry, question, provider, capability):
    route = checked(registry, plan(question))
    call = only(route)
    assert (call.provider, call.capability) == (provider, capability)
