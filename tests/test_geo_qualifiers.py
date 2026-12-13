"""Grammatical qualifiers around a named place or network.

A qualifier is attached to the name with a preposition ("Toulouse in France"), a
predicate follows the name ("the network Toronto uses"), and an instruction can
follow the postal noun ("ZIP codes: list the first five"). None of those words
belong to the place, and the business question is which places a named network
covers. These tests keep that reading general, using entities other than any
evaluation example.
"""

from __future__ import annotations

import asyncio

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.locations import interpret
from pergamon.places import PlaceRoute
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

# Words that belong to the question's predicate or instruction, never to its place.
_LEFTOVER = ("use", "uses", "used", "list", "lists", "listed", "first", "five", "show")


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def checked(registry: ProviderRegistry, route: Route | None) -> Route:
    assert route is not None
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    for item in [*route.calls, *route.alternatives]:
        registry.validate(
            ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
        )
    for item in route.calls:
        for value in item.options.values():
            if isinstance(value, str):
                words = value.casefold().split()
                for word in _LEFTOVER:
                    assert word not in words, (word, item)
    return route


def only(route: Route):
    assert len(route.calls) == 1
    return route.calls[0]


@pytest.mark.parametrize(
    ("question", "name"),
    [
        ("What are the coordinates of Toulouse in France?", "Toulouse, France"),
        ("What are the coordinates of Portland in Oregon?", "Portland, Oregon"),
        ("What is the weather forecast for Bergen in Norway?", "Bergen, Norway"),
    ],
)
def test_a_preposition_before_an_uncommaed_qualifier_is_not_part_of_the_name(
    registry, question, name
):
    route = checked(registry, interpret(question))
    call = only(route)
    assert (call.provider, call.capability) == ("openmeteo", "geocoding.search")
    assert call.options["name"] == name


@pytest.mark.parametrize(
    ("question", "place"),
    [
        ("What's the name of the bike-share network Toronto uses, and which province?", "Toronto"),
        ("Which bike-share network does Lisbon use?", "Lisbon"),
        ("Which bike-share networks does the city of Valencia list?", "Valencia"),
        ("Which Bike Share systems are in Bordeaux?", "Bordeaux"),
    ],
)
def test_a_bike_subject_stops_before_its_predicate(registry, question, place):
    route = checked(registry, interpret(question))
    assert isinstance(route, PlaceRoute) and route.target == place
    call = only(route)
    assert (call.provider, call.capability) == ("citybikes", "networks.search")
    assert call.options["query"] == place


@pytest.mark.parametrize(
    ("question", "country", "state", "city", "limit"),
    [
        ("Boulder, Colorado postal codes: show the first four.", "US", "CO", "Boulder", 4),
        (
            "Savannah, Georgia ZIP codes, list the first two in directory order.",
            "US",
            "GA",
            "Savannah",
            2,
        ),
    ],
)
def test_a_directive_after_the_postal_noun_is_not_part_of_the_city(
    registry, question, country, state, city, limit
):
    route = checked(registry, interpret(question))
    call = only(route)
    assert (call.provider, call.capability) == ("zippopotam", "city.postal_codes")
    assert call.options == {"country": country, "state": state, "city": city}
    assert route.limit == limit


@pytest.mark.parametrize(
    ("question", "network"),
    [
        ("Which cities does Citi Bike serve?", "Citi Bike"),
        ("How many towns does Nextbike list?", "Nextbike"),
    ],
)
def test_a_named_bike_network_answers_the_places_it_covers(registry, question, network):
    route = checked(registry, interpret(question))
    assert isinstance(route, PlaceRoute) and route.target == network
    call = only(route)
    assert (call.provider, call.capability) == ("citybikes", "networks.search")
    assert call.options["query"] == network
    assert "city" in route.fields and "country" in route.fields


@pytest.mark.parametrize(
    "question",
    [
        "How many bike lanes does Utrecht have?",
        "Which cities have the best bike paths?",
        "Which bicycle-friendly cities does the survey cover?",
        "Bicycle-friendly cities in Denmark, and which ones does the survey cover?",
        "How many cycling cities are in the Netherlands?",
    ],
)
def test_a_bike_word_without_a_brand_or_a_coverage_question_does_not_become_network_search(
    registry, question
):
    route = interpret(question)
    if route is not None:
        checked(registry, route)
        assert not any(call.capability == "networks.search" for call in route.calls)
