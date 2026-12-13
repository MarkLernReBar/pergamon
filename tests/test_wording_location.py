"""Wording that states a place, a recall filer or a rail or bike-share subject without a cue.

Every case is a synthetic sentence, routed offline against the registry's own contracts.
"""

from __future__ import annotations

import asyncio

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intents.locations import interpret
from pergamon.places import PlaceRoute
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def routed(registry: ProviderRegistry, question: str) -> PlaceRoute:
    route = interpret(question)
    assert isinstance(route, PlaceRoute), route
    assert route.calls and not route.clarify and not route.unsupported
    for item in [*route.calls, *route.alternatives]:
        registry.validate(
            ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
        )
    return route


@pytest.mark.parametrize(
    ("question", "query"),
    [
        ("Lisbon has a public bike-share system. Which network is it?", "Lisbon"),
        ("Lyon's bike-share: which network is it, and which country code is recorded?", "Lyon"),
        ("Hamburg is served by a bike share scheme. Name the operator.", "Hamburg"),
    ],
)
def test_bike_share_city_opening_a_statement(registry, question, query):
    route = routed(registry, question)
    assert route.calls[0].provider == "citybikes"
    assert route.calls[0].options["query"] == query
    assert route.target == query


@pytest.mark.parametrize(
    ("question", "query"),
    [
        ("Chur station: what's its UIC code, and which longitude is stored?", "Chur"),
        ("Interlaken West station, what UIC code is on record?", "Interlaken West"),
    ],
)
def test_rail_station_opening_a_clause(registry, question, query):
    route = routed(registry, question)
    assert route.calls[0].provider == "swiss-transport"
    assert route.calls[0].options["query"] == query


@pytest.mark.parametrize(
    "question",
    [
        "Show bike-share networks",
        "List bike share systems",
        "Bike-share is popular",
        "Which station has a UIC code",
        "Train stations are busy, what UIC code",
    ],
)
def test_a_capitalised_first_word_is_not_taken_for_a_place(question):
    route = interpret(question)
    assert route is None or not route.calls, route


def test_a_filer_the_question_rules_out_is_excluded_and_the_whole_set_is_read(registry):
    route = routed(
        registry,
        "Among the recalls for the 2019 Toyota Corolla, one was filed by a component supplier "
        "and not by Toyota. Who was it, and what campaign number is it?",
    )
    assert route.exclude == ("toyota",)
    assert route.calls[0].options["limit"] == 100


@pytest.mark.parametrize(
    "tail",
    ["other than Honda", "except Honda", "and not filed by Honda", "excluding Honda"],
)
def test_named_make_is_ruled_out_as_filer(registry, tail):
    route = routed(registry, f"Which 2017 Honda Civic recalls were filed by anyone {tail}?")
    assert route.exclude == ("honda",)


def test_supplier_filer_alone_rules_out_the_maker(registry):
    route = routed(
        registry, "Was any 2016 Subaru Forester recall filed by a parts supplier?"
    )
    assert route.exclude == ("subaru",)


def test_plain_recall_question_excludes_nobody(registry):
    route = routed(registry, "Has the 2019 Honda Accord been recalled for a fuel pump problem?")
    assert route.exclude == ()
    assert route.calls[0].options["limit"] == 20


def test_the_island_itself_names_the_place_not_the_first_capitalised_word(registry):
    route = routed(
        registry,
        "Cars are banned on Bald Head Island off North Carolina. For the island itself, "
        "which ZIP code and which US state are shown on its map record?",
    )
    assert route.calls[0].options["query"] == "Bald Head Island"
    assert route.target == "Bald Head Island"
    assert route.unique


def test_the_city_itself_picks_the_phrase_that_carries_the_type_word(registry):
    route = routed(
        registry,
        "Tours leave from Salt Lake City every day. For the city itself, which state does "
        "the map record give, and what latitude?",
    )
    assert route.target == "Salt Lake City"


def test_an_itself_with_no_matching_name_asks_instead_of_inventing_one():
    route = interpret(
        "Cars are banned there. For the island itself, which ZIP code is shown on the map record?"
    )
    assert route is not None and not route.calls
    assert route.clarify


def test_a_described_subject_yields_the_name_inside_it(registry):
    route = routed(
        registry,
        "The three-tiered waterfall Dettifoss is well known. Which country does the map record "
        "give for it, and which latitude?",
    )
    assert route.calls[0].options["query"] == "Dettifoss"


@pytest.mark.parametrize(
    "question",
    [
        "Hanoi is a Vietnamese city. Which province is it part of, and what latitude appears "
        "on its map record?",
        "Nagoya, a city in Japan. Which prefecture is it in, and what latitude does the map "
        "record show?",
    ],
)
def test_a_statement_that_the_target_is_a_city_marks_it_a_settlement(registry, question):
    route = routed(registry, question)
    assert route.settlement is True


def test_a_name_only_stated_in_passing_is_not_a_settlement(registry):
    route = routed(
        registry,
        "Hanoi has a famous lake. Which country and latitude does the map record give for Hanoi?",
    )
    assert route.settlement is False


@pytest.mark.parametrize(
    ("question", "name"),
    [
        ("Give the UIC station code for Luzern and the latitude recorded for it.", "Luzern"),
        ("For the Swiss station listed as Brig (not its bus stops), what is the UIC code?", "Brig"),
    ],
)
def test_rail_name_ends_before_a_second_field_or_an_exclusion(registry, question, name):
    assert routed(registry, question).calls[0].options["query"] == name


def test_station_pronoun_without_a_name_needs_clarification():
    route = interpret("What is the UIC station code for it?")
    assert route and route.clarify and not route.calls
