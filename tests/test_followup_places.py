from __future__ import annotations

import asyncio

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intents import civic
from pergamon.intents.locations import _countries, interpret
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def only_call(registry: ProviderRegistry, question: str):
    route = interpret(question)
    assert route is not None and not route.clarify and not route.unsupported
    assert len(route.calls) == 1
    item = route.calls[0]
    registry.validate(
        ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
    )
    return item


@pytest.mark.parametrize(
    ("question", "name"),
    [
        ("Where is the Angolan city of Luanda, and which province is it in?", "Luanda, Angola"),
        ("Where is the Ugandan city of Kampala, and which district is it in?", "Kampala, Uganda"),
        (
            "Where is the Chilean port city of Valparaíso, and which region is it in?",
            "Valparaíso, Chile",
        ),
    ],
)
def test_nationality_adjective_ending_in_a_changed_vowel_names_the_country(
    registry, question, name
):
    item = only_call(registry, question)
    assert (item.provider, item.capability) == ("openmeteo", "geocoding.search")
    assert item.options["name"] == name


def test_words_that_only_resemble_a_nationality_do_not_name_a_country():
    assert _countries("a cubic metre of malic acid in italic type") == []


@pytest.mark.parametrize(
    ("question", "code", "district"),
    [
        (
            "Which Scottish city does the UK postcode district EH1 sit in, and where does "
            "the postal dataset put its centre?",
            "GB",
            "EH1",
        ),
        (
            "Which Welsh city does the UK postcode district CF10 sit in, and where does "
            "the postcode dataset place its centre?",
            "GB",
            "CF10",
        ),
    ],
)
def test_a_source_named_inside_a_place_question_is_not_a_catalog_request(
    registry, question, code, district
):
    assert civic.catalog(question) is None
    item = only_call(registry, question)
    assert (item.provider, item.capability) == ("zippopotam", "postal.lookup")
    assert item.options == {"country": code, "postal_code": district}


def test_a_dataset_that_is_the_object_of_a_request_still_reaches_the_catalog():
    route = civic.catalog("Show me the dataset Boston publishes about permits")
    assert route is not None and len(route.calls) == 1
    assert route.calls[0].capability == "datasets.search"
    assert civic.catalog("Which datasets does the city of Boston publish?") is not None


@pytest.mark.parametrize(
    ("question", "query"),
    [
        (
            "In the Ticino capital Bellinzona, where is the railway station entry named "
            "just Bellinzona, and what is its station ID?",
            "Bellinzona",
        ),
        (
            "In the Jura capital Delémont, where is the station entry called simply "
            "Delémont, and what is its id?",
            "Delémont",
        ),
        (
            "In the Neuchâtel canton, where is the railway station named Neuchâtel (Gare), "
            "and what is its station ID?",
            "Neuchâtel (Gare)",
        ),
        ("Where is the station named Biel/Bienne?", "Biel/Bienne"),
    ],
)
def test_a_station_named_in_the_question_is_searched_by_its_own_spelling(
    registry, question, query
):
    item = only_call(registry, question)
    assert (item.provider, item.capability) == ("swiss-transport", "locations.search")
    assert item.options["query"] == query


def test_country_qualified_city_reaches_the_final_plan(registry):
    from pergamon.intent import plan_question
    from pergamon.planning import PlanRequest

    question = "Where is the Croatian city of Split, and which county is it in?"
    plan = plan_question(registry, PlanRequest(task=question))
    assert plan.question_status == "ready"
    assert plan.calls[0].options["name"] == "Split, Croatia"


def test_current_temperature_keeps_the_place_after_a_time_phrase(registry):
    from pergamon.intent import plan_question
    from pergamon.planning import PlanRequest

    task = PlanRequest(task="How warm is it right now in Oslo, Norway?")
    plan = plan_question(registry, task)
    assert plan.question_status == "ready" and plan.calls[0].provider == "openmeteo"
    assert plan.calls[0].options["name"] == "Oslo, Norway"
