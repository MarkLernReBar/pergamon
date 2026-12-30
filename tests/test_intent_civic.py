"""Routing for public spending records and open-data catalog search.

Every executable expectation is validated against the installed registry, so a
provider, capability or option rename fails here instead of at request time.  The
cases are ordinary questions, not benchmark lookups: a recipient, market or city
named in a test exercises general extraction, and the portal cases read the
publisher catalog rather than a list written by hand.

One opt-in test reads the live sources: PERGAMON_CIVIC_LIVE=1.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator

import httpx
import pytest

from pergamon.cache import build_cache
from pergamon.config import Settings
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.civic import interpret
from pergamon.providers.factory import build_adapters
from pergamon.providers.portals import publishers
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordsRequest, Research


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
    """The portal provider the catalog actually registers for this host."""
    for publisher in publishers():
        if publisher.base == f"https://{host}":
            return publisher.id
    raise AssertionError(host)


NEW_YORK = _portal_id("data.cityofnewyork.us")
BOSTON = _portal_id("data.boston.gov")
AUSTIN = _portal_id("datahub.austintexas.gov")

EXECUTABLE = (
    # US federal awards: recipient, keyword, count, year window and grant types.
    (
        "Which federal awards went to Boeing in 2024?",
        "usaspending",
        "awards.search",
        {"query": "Boeing", "start_date": "2024-01-01", "end_date": "2024-12-31"},
    ),
    (
        "Show me 5 federal contracts awarded to Johnson & Johnson.",
        "usaspending",
        "awards.search",
        {"query": "Johnson & Johnson", "limit": 5},
    ),
    (
        "Federal grants to the University of Michigan since 2022",
        "usaspending",
        "awards.search",
        {"query": "University of Michigan", "start_date": "2022-01-01"},
    ),
    (
        "Which federal agencies awarded the most money to Lockheed Martin?",
        "usaspending",
        "awards.search",
        {"query": "Lockheed Martin"},
    ),
    # Non-US procurement, one per registered market.
    ("EU tenders for road salt", "ted", "notices.search", {"keywords": "road salt"}),
    (
        "UK procurement notices for IT support services",
        "contracts-finder",
        "notices.search",
        {"keyword": "IT support services"},
    ),
    (
        "World Bank procurement notices for water treatment equipment",
        "worldbank-procurement",
        "notices.search",
        {"query": "water treatment equipment"},
    ),
    # Municipal catalogs, resolved from the publisher registry.
    (
        "NYC open data datasets about restaurant inspections",
        NEW_YORK,
        "datasets.search",
        {"query": "restaurant inspections"},
    ),
    (
        "Which datasets does the city of Boston publish on building permits?",
        BOSTON,
        "datasets.search",
        {"query": "building permits"},
    ),
    (
        "Show me 5 datasets from the Austin open data portal about permits",
        AUSTIN,
        "datasets.search",
        {"query": "permits", "limit": 5},
    ),
)


@pytest.mark.parametrize(("question", "provider", "capability", "options"), EXECUTABLE)
def test_routes_resolve_to_the_registered_operation(
    registry: ProviderRegistry,
    question: str,
    provider: str,
    capability: str,
    options: dict[str, object],
) -> None:
    route = _validated(registry, _route(question))
    first = route.calls[0]
    assert (first.provider, first.capability) == (provider, capability)
    assert {name: first.options[name] for name in options} == options


def test_grant_questions_request_grant_award_types_and_stop_at_today(
    registry: ProviderRegistry,
) -> None:
    route = _validated(registry, _route("Federal grants to the University of Michigan since 2022"))
    assert route.calls[0].options["award_type_codes"] == ["02", "03", "04", "05", "F001", "F002"]
    assert "end_date" not in route.calls[0].options
    assert "2022" in route.scope


def test_award_windows_and_counts_are_reported_honestly(registry: ProviderRegistry) -> None:
    route = _validated(registry, _route("Federal contracts to Ford Motor Company in 2019-2021"))
    assert route.calls[0].options["start_date"] == "2019-01-01"
    assert route.calls[0].options["end_date"] == "2021-12-31"
    assert "2019-2021" in route.scope
    assert route.limit is None

    counted = _validated(registry, _route("List 3 federal awards to Boeing."))
    assert counted.limit == 3 and counted.calls[0].options["limit"] == 3


def test_awards_are_never_a_contract_opportunity_search(registry: ProviderRegistry) -> None:
    route = _route("US federal contract opportunities for janitorial services")
    assert route.unsupported and "USAspending" in route.unsupported
    assert not route.calls


def test_rankings_abstain_instead_of_matching_a_dimension_word() -> None:
    awards = _route("Which companies won the most federal contracts in Texas?")
    assert awards.unsupported and "does not rank" in awards.unsupported
    assert not awards.calls
    notices = _route("Which EU country has the most procurement notices?")
    assert notices.unsupported and not notices.calls


def test_procurement_market_choice_and_coverage(registry: ProviderRegistry) -> None:
    choice = _route("Find a public tender for office furniture")
    assert choice.clarify and "TED" in choice.clarify and not choice.calls

    covered = _route("Canadian federal tenders for road salt")
    assert covered.unsupported and "Contracts Finder" in covered.unsupported

    keyword = _route("EU tenders")
    assert keyword.clarify and "keyword" in keyword.clarify


def test_dataset_routes_only_promise_what_the_catalog_registers(
    registry: ProviderRegistry,
) -> None:
    def capabilities(provider: str) -> set[str]:
        return {capability.id for capability in registry.get(provider).descriptor.capabilities}

    # The catalog lists its registered operations and leaves row reads to the
    # dataset records returned by search.
    assert capabilities(BOSTON) == {
        "datasets.search",
        "datasets.describe",
        "records.query",
    }
    assert "records.query" in capabilities(NEW_YORK)
    for question, provider in (
        ("Show me Boston's open data catalog", BOSTON),
        ("NYC open data datasets about restaurant inspections", NEW_YORK),
    ):
        route = _validated(registry, _route(question))
        assert route.kind == "dataset"
        assert (route.calls[0].provider, route.calls[0].capability) == (
            provider,
            "datasets.search",
        )
        assert "datasets.search" in route.scope or "dataset catalog" in route.scope


def test_a_named_city_reads_the_registered_host_not_a_hand_list() -> None:
    for name, host in (
        ("New York", "data.cityofnewyork.us"),
        ("Boston", "data.boston.gov"),
        ("Austin", "datahub.austintexas.gov"),
        ("Paris", None),
    ):
        route = _route(f"Which {name} open data datasets cover air quality?")
        assert route.calls, name
        assert route.calls[0].provider.startswith("portal-")
        if host:
            assert route.calls[0].provider == _portal_id(host)


def test_a_portal_host_and_a_service_number_survive_extraction(
    registry: ProviderRegistry,
) -> None:
    by_host = _validated(registry, _route("What datasets does data.boston.gov have?"))
    assert by_host.calls[0].provider == BOSTON and by_host.calls[0].options == {}

    numbered = _validated(
        registry, _route("Show me the open data for the city of Boston on 311 requests")
    )
    assert numbered.calls[0].options["query"] == "311 requests"


def test_missing_subject_is_a_specific_clarification() -> None:
    awards = _route("Which federal awards were largest?")
    assert awards.clarify and "recipient" in awards.clarify
    assert awards.kind == "awards" and not awards.calls

    keyword = _route("EU procurement notices")
    assert keyword.clarify and "keyword" in keyword.clarify

    portal = _route("Find open datasets about city planning")
    assert portal.clarify and "portal" in portal.clarify
    assert portal.kind == "dataset" and not portal.calls


def test_an_unregistered_city_reports_coverage_not_absence() -> None:
    route = _route("Datasets in Spokane about crime")
    assert route.unsupported
    assert "Spokane" in route.unsupported and "registered" in route.unsupported
    assert not route.calls


@pytest.mark.parametrize(
    "question",
    (
        "What is the FDIC certificate number for Boston Private Bank?",
        "Which legal entity owns Boeing?",
        "Chicago business license lookup",
        "Show me liquor licences issued in Boston",
        "Are there federal jobs in Boston?",
        "MBTA bus schedule for route 1",
        "Find academic papers about federal awards",
        "What is the capital of France?",
        "Who is the CEO of Boeing?",
        "How do I apply for a federal grant for a small business?",
        "Find datasets about protein folding",
        "Show me datasets in 2023 about crime",
        "What is the weather in Boston?",
        "What is the population of Austin?",
    ),
)
def test_other_domains_are_not_intercepted(question: str) -> None:
    assert interpret(question) is None


@pytest.mark.parametrize(
    "question",
    (
        "Which federal awards went to Boeing in 2024?",
        "EU tenders for road salt",
        "Find a public tender for office furniture",
        "NYC open data datasets about restaurant inspections",
        "Datasets in Chicago about crime",
    ),
)
def test_route_outcome_is_exactly_one_of_calls_or_messages(question: str) -> None:
    route = _route(question)
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1


@pytest.mark.skipif(
    not os.environ.get("PERGAMON_CIVIC_LIVE"),
    reason="live reads are opt-in; set PERGAMON_CIVIC_LIVE=1",
)
async def test_live_routes_return_real_records() -> None:
    settings = Settings(env="development", request_timeout_seconds=30, min_host_interval_seconds=0)
    http = HttpGateway(settings)
    try:
        registry = ProviderRegistry(build_adapters(settings, http))
        research = Research(
            registry,
            Gateway(settings=settings, registry=registry, http=http, cache=build_cache(settings)),
            timeout=30,
        )
        for question, provider in (
            ("Which federal awards went to Boeing in 2024?", "usaspending"),
            ("EU tenders for road salt", "ted"),
            ("NYC open data datasets about restaurant inspections", NEW_YORK),
        ):
            route = _route(question)
            evidence = await research.read(RecordsRequest(calls=route.calls), "live")
            source = evidence.sources[0]
            assert source.status == "ok", (question, source.status, source.error)
            assert source.records and source.call.provider == provider
    finally:
        await http.close()
