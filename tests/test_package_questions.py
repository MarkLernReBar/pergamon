"""Package lookups stay project-specific: a descriptive clue is not a name.

These cases exercise general extraction, ecosystem syntax and the declared
selection contract.  The live check is opt-in with ``PERGAMON_PACKAGE_LIVE=1``
and reads only public registry metadata.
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
from pergamon.intents.software_media import (
    PackageRoute,
    collect,
    interpret,
    wants_package_suggestion,
)
from pergamon.providers.factory import build_adapters
from pergamon.questions import AskRequest, Coverage, Report
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordsRequest, Research
from pergamon.run import Run


@pytest.fixture(scope="module")
def registry() -> Iterator[ProviderRegistry]:
    gateway = HttpGateway(
        Settings(env="development"),
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )
    try:
        yield ProviderRegistry(build_adapters(Settings(env="development"), gateway))
    finally:
        asyncio.run(gateway.close())


def _route(question: str, *, suggestion: str | None = None) -> Route:
    route = interpret(question, suggestion=suggestion)
    assert isinstance(route, Route), question
    return route


def _validated(registry: ProviderRegistry, route: Route) -> Route:
    for item in (*route.calls, *route.alternatives):
        registry.validate(item)
    return route


def test_explicit_project_outranks_a_supplied_candidate(registry: ProviderRegistry) -> None:
    route = _validated(
        registry,
        _route(
            "What is the homepage of the Python package requests?",
            suggestion="urllib3",
        ),
    )
    assert route.calls[0].options == {"project": "requests"}


def test_indirect_lookup_requests_a_candidate_not_a_clue_word(
    registry: ProviderRegistry,
) -> None:
    question = (
        "Python's package catalog lists a foundational library. "
        "What does its summary say?"
    )
    assert wants_package_suggestion(question)

    without = _route(question)
    assert without.calls == [] and without.clarify

    route = _validated(registry, _route(question, suggestion="pytest"))
    assert route.calls[0].provider == "pypi"
    assert route.calls[0].options == {"project": "pytest"}


def test_broad_descriptive_word_is_not_taken_as_a_project_name() -> None:
    question = (
        "The Python package index carries an entry for one particular library; "
        "what description does that entry show?"
    )
    assert wants_package_suggestion(question)
    route = _route(question)
    assert route.calls == [] and route.clarify


def test_quoted_fragments_are_not_names_unless_attached_to_a_package_noun(
    registry: ProviderRegistry,
) -> None:
    question = (
        "Which Node.js library fuses the words 'red' and 'green' into one name, "
        "and how does its package record describe it?"
    )
    assert wants_package_suggestion(question)
    assert _route(question).calls == []

    route = _validated(registry, _route(question, suggestion="redgreen"))
    assert route.calls[0].provider == "npmjs"
    assert route.calls[0].options == {"package": "redgreen"}


def test_suggestion_is_normalized_to_ecosystem_syntax(registry: ProviderRegistry) -> None:
    python = _validated(registry, _route(
        "Which Python package provides interface declarations, and what does its summary say?",
        suggestion="Zope.Interface",
    ))
    assert python.calls[0].options == {"project": "zope-interface"}

    rust = _validated(registry, _route(
        "Which Rust crate parses configuration files, and what does its homepage say?",
        suggestion="serde_json",
    ))
    assert rust.calls[0].options == {"crate": "serde-json"}

    node = _validated(registry, _route(
        "Which JavaScript package provides typings for the runtime, "
        "and what does its description say?",
        suggestion="@Types/Node",
    ))
    assert node.calls[0].options == {"package": "@types/node"}


def test_implausible_candidate_clarifies_instead_of_looking_it_up() -> None:
    route = _route(
        "Which Python library is used for numeric work, and what does its description say?",
        suggestion="two separate words",
    )
    assert route.calls == [] and route.clarify
    assert "two separate words" in route.clarify


def test_named_project_keeps_its_own_ecosystem(registry: ProviderRegistry) -> None:
    route = _validated(registry, _route(
        "Which Ruby gem provides a web server interface, and what does its description say?",
        suggestion="rack",
    ))
    assert route.calls[0].provider == "rubygems"
    assert route.calls[0].options == {"query": "rack"}


def test_nuget_search_declares_brand_selection(registry: ProviderRegistry) -> None:
    question = (
        "The .NET JSON library branded 'Json.NET' is implemented by which package, "
        "and what does its description say?"
    )
    route = _validated(registry, _route(question))
    assert isinstance(route, PackageRoute)
    assert route.selection == "brand"
    assert route.subject == "Json.NET"
    assert route.calls[0].options == {"query": "Json.NET"}


def test_maven_search_declares_coordinate_selection_and_publisher(
    registry: ProviderRegistry,
) -> None:
    question = (
        "Java projects use Google's Gson to serialize JSON. "
        "Which Maven artifact coordinate records it?"
    )
    route = _validated(registry, _route(question, suggestion="gson"))
    assert isinstance(route, PackageRoute)
    assert route.selection == "coordinate"
    assert route.vendor == "Google"
    assert route.subject == "gson"
    assert route.calls[0].options == {"query": "a:gson AND g:*google*"}


def test_topic_discovery_and_bare_nouns_do_not_request_a_candidate() -> None:
    assert not wants_package_suggestion("Which 8 npm packages parse spreadsheets?")
    assert not wants_package_suggestion("What is the license of the package?")


@pytest.mark.skipif(
    not os.environ.get("PERGAMON_PACKAGE_LIVE"),
    reason="live registry reads are opt-in; set PERGAMON_PACKAGE_LIVE=1",
)
async def test_live_package_metadata_returns_publisher_content() -> None:
    settings = Settings(env="development", request_timeout_seconds=30, min_host_interval_seconds=1)
    http = HttpGateway(settings)
    try:
        registry = ProviderRegistry(build_adapters(settings, http))
        research = Research(
            registry,
            Gateway(settings=settings, registry=registry, http=http, cache=build_cache(settings)),
            timeout=30,
        )
        for question, title, field, expected in (
            (
                "What does the PyPI summary say for the Python package httpx?",
                "httpx",
                "summary",
                "HTTP",
            ),
            ("What is the homepage of the npm package chalk?", "chalk", "url", "chalk"),
        ):
            route = _route(question)
            evidence = await research.read(RecordsRequest(calls=route.calls), "live")
            source = evidence.sources[0]
            assert source.status == "ok", (question, source.status, source.error)
            record = source.records[0]
            assert record.title == title
            if field == "url":
                assert record.url and expected in record.url
            else:
                summary = record.facts.get("summary")
                assert isinstance(summary, str) and expected in summary

        question = (
            "Which PHP package defines the common logging interface, "
            "and what detail page does its record show?"
        )
        route = interpret(question, suggestion="psr/log")
        assert isinstance(route, PackageRoute) and route.selection == "coordinate"
        request = AskRequest(question=question)
        report = Report(
            status="preview",
            question=question,
            guidance="",
            recipe=request,
            calls=route.calls,
            coverage=Coverage(scope=route.scope),
        )
        run = Run(research, request, report, "live")
        rows = await collect(run, route)
        assert len(rows) == 1
        assert rows[0].fields["title"].value == "psr/log"
        assert rows[0].fields["url"].value == "https://packagist.org/packages/psr/log"
        assert "logging" in str(rows[0].fields["summary"].value).lower()
    finally:
        await http.close()
