"""Explicit repository searches route to their catalog and nothing else.

Every emitted call is validated against the real adapter contract in this tree,
so a filter the publisher does not accept fails here rather than at runtime.
Nothing contacts the network.
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route, call
from pergamon.intents.repositories import CATALOGS, RepositoryQuery, interpret
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

POSITIVE = [
    (
        "Search Zenodo for urban heat island measurements",
        "zenodo",
        "records.search",
        "query",
        "urban heat island measurements",
        None,
    ),
    (
        "Find DataCite DOIs about tidal wetland carbon",
        "datacite",
        "dois.search",
        "query",
        "tidal wetland carbon",
        None,
    ),
    (
        "Search DOAJ for articles on open peer review",
        "doaj",
        "articles.search",
        "query",
        "open peer review",
        None,
    ),
    (
        "Find OSF projects about replication in psychology",
        "osf",
        "projects.search",
        "query",
        "replication in psychology",
        None,
    ),
    (
        "NASA technical reports about lithium-sulfur batteries",
        "nasa-ntrs",
        "citations.search",
        "query",
        "lithium-sulfur batteries",
        None,
    ),
    (
        "Search OSTI for records on grid-scale storage",
        "osti",
        "records.search",
        "query",
        "grid-scale storage",
        None,
    ),
    (
        "Look for OpenReview notes about dataset contamination",
        "openreview",
        "notes.search",
        "term",
        "dataset contamination",
        None,
    ),
    (
        "Find HAL deposits about turbulence modelling",
        "hal",
        "publications.search",
        "query",
        "turbulence modelling",
        None,
    ),
    (
        "Search DOE OSTI for 3 records on fusion blankets",
        "osti",
        "records.search",
        "query",
        "fusion blankets",
        3,
    ),
    (
        "Which Zenodo records mention permafrost thaw?",
        "zenodo",
        "records.search",
        "query",
        "permafrost thaw",
        None,
    ),
    (
        "List 10 NTRS citations about aerogels",
        "nasa-ntrs",
        "citations.search",
        "query",
        "aerogels",
        10,
    ),
    (
        "Show 5 Zenodo records about pollinator habitat",
        "zenodo",
        "records.search",
        "query",
        "pollinator habitat",
        5,
    ),
]

NONE = [
    # Two catalogs named: one query cannot serve both.
    "Search Zenodo and DataCite for tidal flat sediment",
    # No catalog named, so no query is inferred from the topic.
    "Search repositories for urban heat data",
    # Catalog named but no subject.
    "Find Zenodo",
    "Search DOAJ for records",
    # Filters these search contracts do not publish.
    "Search Zenodo for datasets from 2023",
    "Search Zenodo for 2023 records about glaciers",
    "Search Zenodo for glaciers in 2023",
    "Sort Zenodo records by date",
    "Newest Zenodo records about air quality",
    # Unrelated questions.
    "List Chicago's active commercial HVAC businesses",
    "Find papers about attention",
    "What is the weather in Boston?",
    "Search OpenStreetMap for bicycle parking",
    # Cross-domain catalogs stay with their own paths.
    "Search PubMed for CRISPR screens",
    "Find preprints on bioRxiv about protein folding",
    "Search NVD for recent CVEs",
    "Search ClinicalTrials for melanoma trials",
    # Exact persistent identifiers are resolved elsewhere.
    "Search Zenodo for record 10.5281/zenodo.1234567",
    "Find DOI 10.1234/abcd in DataCite",
    "Show Zenodo record 7654321",
]


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    yield ProviderRegistry(build_adapters(settings, http))
    asyncio.run(http.close())


def _validated(registry: ProviderRegistry, route: Route) -> Route:
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    for item in (*route.calls, *route.alternatives):
        registry.validate(item)
    return route


@pytest.mark.parametrize(("question", "catalog", "capability", "field", "query", "limit"), POSITIVE)
def test_explicit_catalog_search(registry, question, catalog, capability, field, query, limit):
    route = interpret(question)
    assert isinstance(route, RepositoryQuery)
    assert route.catalog == catalog
    assert route.query == query and route.subject == query
    (item,) = _validated(registry, route).calls
    spec = CATALOGS[catalog]
    assert (item.provider, item.capability) == (spec.provider, capability)
    assert item.options[field] == query
    assert set(item.options) <= {field, spec.limit_field}
    assert "page" not in item.options
    if limit is None:
        assert spec.limit_field not in item.options
    else:
        assert item.options[spec.limit_field] == limit
    assert spec.label in route.scope
    assert not route.alternatives


def test_requested_page_is_capped_at_the_published_limit(registry):
    route = interpret("Show 200 Zenodo records about ocean heat content")
    assert isinstance(route, RepositoryQuery)
    (item,) = _validated(registry, route).calls
    assert item.options["size"] == CATALOGS["zenodo"].limit_cap
    assert route.limit == CATALOGS["zenodo"].limit_cap


def test_interpretation_is_deterministic():
    first = interpret("Search Zenodo for urban heat island measurements")
    second = interpret("Search Zenodo for urban heat island measurements")
    assert first and second and first.model_dump() == second.model_dump()


def test_route_model_rejects_an_unknown_field():
    with pytest.raises(ValidationError):
        RepositoryQuery(
            catalog="zenodo",
            query="turbulence",
            calls=[call("zenodo", "records.search", query="turbulence")],
            year=2023,
        )


def test_route_model_requires_one_outcome():
    with pytest.raises(ValidationError):
        RepositoryQuery(catalog="zenodo", query="turbulence")


@pytest.mark.parametrize("question", NONE)
def test_no_route_without_an_explicit_in_scope_search(question):
    assert interpret(question) is None


@pytest.mark.parametrize("question", ["", "   ", "zenodo"])
def test_no_route_without_a_search(question):
    assert interpret(question) is None
