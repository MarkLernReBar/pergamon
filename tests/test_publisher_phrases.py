"""Publisher and subject extraction for open-data catalog questions.

Every reported failure had one shape: the question names a publisher, and the
phrase sent to the catalog was a fragment of that mention — a possessive, a
parent-domain label, a category word, or a whole narrative clause — instead of
the subject.  So the tests below check two independent things for each question:
which publisher the registry entry resolves to, and that the phrase is the
subject the question states, with no filler.

Publisher identity is read back from the installed catalog rather than asserted
against a hand-kept id, and nothing here reaches the network.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.civic import interpret
from pergamon.providers.factory import build_adapters
from pergamon.providers.portals import publishers
from pergamon.registry import ProviderRegistry


@pytest.fixture(scope="module")
def registry() -> Iterator[ProviderRegistry]:
    settings = Settings(env="development")
    gateway = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )
    try:
        yield ProviderRegistry(build_adapters(settings, gateway))
    finally:
        asyncio.run(gateway.close())


def _route(question: str) -> Route:
    route = interpret(question)
    assert isinstance(route, Route), question
    return route


def _validated(registry: ProviderRegistry, route: Route) -> Route:
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    for item in (*route.calls, *route.alternatives):
        registry.validate(item)
    return route


def _portal_id(host: str) -> str:
    """The portal the catalog registers for this host."""
    for publisher in publishers():
        if publisher.host == host:
            return publisher.id
    raise AssertionError(host)


NEW_YORK = _portal_id("data.cityofnewyork.us")
BOSTON = _portal_id("data.boston.gov")
AUSTIN = _portal_id("datahub.austintexas.gov")
MELBOURNE = _portal_id("data.melbourne.vic.gov.au")
TEXAS = _portal_id("data.texas.gov")


def _query(route: Route) -> str:
    return str(route.calls[0].options.get("query"))


def test_a_possessive_publisher_mention_is_not_the_search_phrase(
    registry: ProviderRegistry,
) -> None:
    route = _validated(registry, _route("Find datasets about bike lanes on New York City's portal"))
    assert route.calls[0].provider == NEW_YORK
    assert _query(route) == "bike lanes"


def test_a_shared_state_label_resolves_to_the_portals_own_domain(
    registry: ProviderRegistry,
) -> None:
    # Several registered portals sit under a texas host; the one whose own label is
    # the state is the publisher the question named.
    route = _validated(registry, _route("Search Texas open data for groundwater well datasets."))
    assert route.calls[0].provider == TEXAS
    assert _query(route) == "groundwater well"


def test_a_subject_noun_after_the_category_word_is_not_a_place(
    registry: ProviderRegistry,
) -> None:
    route = _validated(
        registry, _route("Look for parking datasets on the Melbourne council data portal.")
    )
    assert route.calls[0].provider == MELBOURNE
    assert _query(route) == "parking"


def test_a_two_word_publisher_name_does_not_become_the_topic(
    registry: ProviderRegistry,
) -> None:
    route = _validated(registry, _route("Search Analyze Boston for datasets about 311 requests."))
    assert route.calls[0].provider == BOSTON
    assert _query(route) == "311 requests"


def test_a_repository_subject_drops_catalog_filler(registry: ProviderRegistry) -> None:
    route = _validated(
        registry, _route("Search ArcGIS Online for public datasets about floodplains.")
    )
    assert route.calls[0].capability == "catalog.search"
    assert _query(route) == "floodplains"


@pytest.mark.parametrize(
    ("question", "place"),
    (
        ("Datasets in Chattanooga about permit volumes", "Chattanooga"),
        ("Which Chicago open data datasets cover air quality?", "Chicago"),
    ),
)
def test_a_place_the_registry_does_not_hold_is_reported_not_guessed(
    registry: ProviderRegistry, question: str, place: str
) -> None:
    route = _validated(registry, _route(question))
    assert route.unsupported and place in route.unsupported
    assert "registered" in route.unsupported
    assert not route.calls


def test_unseen_places_and_wording_keep_the_subject(registry: ProviderRegistry) -> None:
    for question, provider, phrase in (
        ("Which datasets in the Atlanta open data portal cover tree canopy?", None, "tree canopy"),
        (
            "Search the Melbourne open data portal for datasets about bicycle counts",
            MELBOURNE,
            "bicycle counts",
        ),
        (
            "Find datasets about street trees published by the New York open data portal",
            NEW_YORK,
            "street trees",
        ),
        ("Show me datasets from data.texas.gov about water wells", TEXAS, "water wells"),
    ):
        route = _validated(registry, _route(question))
        assert route.calls[0].provider.startswith("portal-")
        if provider is not None:
            assert route.calls[0].provider == provider
        assert _query(route) == phrase


def test_a_subject_that_reads_like_another_publisher_stays_the_subject(
    registry: ProviderRegistry,
) -> None:
    # "Boston Ferns" is the subject; the portal the question attaches to is Austin's.
    route = _validated(
        registry, _route("Find datasets about Boston Ferns on the Austin open data portal")
    )
    assert route.calls[0].provider == AUSTIN
    assert _query(route) == "Boston Ferns"


def test_the_subject_is_not_truncated_at_a_connective(registry: ProviderRegistry) -> None:
    route = _validated(
        registry,
        _route("Find datasets about permits for food trucks on the Boston open data portal"),
    )
    assert _query(route) == "permits for food trucks"

    transit = _validated(registry, _route("Datasets about public transit in Boston open data"))
    assert _query(transit) == "public transit"
    land = _validated(registry, _route("Find datasets about land cover in Boston open data"))
    assert _query(land) == "land cover"


def test_a_catalog_request_without_a_subject_browses(registry: ProviderRegistry) -> None:
    for question in (
        "Show me Boston's open data catalog",
        "What datasets does data.boston.gov offer?",
    ):
        route = _validated(registry, _route(question))
        assert route.calls[0].provider == BOSTON
        assert route.calls[0].options == {}


def test_a_row_request_without_a_named_dataset_asks_which_one(
    registry: ProviderRegistry,
) -> None:
    route = _validated(registry, _route("Show me the rows in the New York open data portal"))
    assert route.clarify and "dataset" in route.clarify
    assert not route.calls


SUBJECT_CASES = (
    "Find datasets about bike lanes on New York City's open data portal.",
    "Search Texas open data for groundwater well datasets.",
    "Look for parking datasets on the Melbourne council data portal.",
    "Search Analyze Boston for datasets about 311 requests.",
    "Search ArcGIS Online for public datasets about floodplains.",
    "Which datasets in the Atlanta open data portal cover tree canopy?",
)


@pytest.mark.parametrize("question", SUBJECT_CASES)
def test_the_phrase_is_taken_from_the_question_without_filler(
    registry: ProviderRegistry, question: str
) -> None:
    route = _validated(registry, _route(question))
    phrase = _query(route)
    assert phrase
    assert phrase.casefold() not in {"datasets", "open data", "about", "public datasets"}
    words = {word.strip(".,;:?!").casefold() for word in question.split()}
    for word in phrase.split():
        if not word[0].isdigit():
            assert word.strip(".,;:?!").casefold() in words, (question, phrase)
