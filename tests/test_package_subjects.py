"""A request that describes a job is resolved by its published evidence.

The wording is ordinary prose, so most of its words are connectives and verbs:
"before", "took", "people", "advertises".  None of them is a project identifier,
and the language the request is framed in still has to decide the catalog.  The
clue is therefore the job, and the catalog record supplies the name.  When the
question gives a role rather than a name, the record that projects actually adopt
is selected on published usage evidence - download activity - not on how many
words of the sentence it happens to repeat.

Catalogs and questions here are invented, so the rules are exercised without
relying on any real project or on any network read.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intent import decide
from pergamon.packages import interpret
from pergamon.planning import PlanRequest
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

ROLE_REQUESTS = (
    (
        "Most analysts install one foundational library before doing any chart plotting "
        "work in Python. Which one is it, and what one-line description does its index "
        "entry carry?",
        "wikipedia",
        "pages.search",
    ),
    (
        "Which Node.js utility library gained its name by fusing 'fer' and 'rous' into a "
        "single word? What description does its package record give?",
        "npmjs",
        "packages.search",
    ),
    (
        "The Rust crate most projects rely on for converting structs into JSON and back - "
        "which one is it, and what homepage does its record carry?",
        "crates",
        "crates.search",
    ),
    (
        "Which Ruby gem describes itself as a complete web application framework, and what "
        "catalog page does its record link to?",
        "rubygems",
        "gems.search",
    ),
    (
        "For application logging, PHP projects usually pull in one package. What identifier, "
        "description and detail address does its record show?",
        "packagist",
        "packages.search",
    ),
)

CONNECTIVES = frozenset(
    "before after took gained people advertises usually install installs most one package".split()
)


def _app(settings: Settings, handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def _ask(api: TestClient, question: str) -> dict[str, Any]:
    body: dict[str, Any] = (
        api.post("/v1/ask", json={"question": question, "fresh": True}).raise_for_status().json()
    )
    return body


@pytest.mark.parametrize(("question", "provider", "capability"), ROLE_REQUESTS)
def test_a_described_job_routes_to_its_own_catalog(
    question: str, provider: str, capability: str
) -> None:
    clue = interpret(question)
    assert clue is not None
    assert (clue.calls[0].provider, clue.calls[0].capability) == (provider, capability)
    # No single-record read and no identifier taken from the prose: the catalog
    # search is what carries the role, and it never runs on a connective word.
    assert not any(c.capability.endswith(".get") for c in clue.calls)
    for emitted in clue.calls:
        texts = [value for value in emitted.options.values() if isinstance(value, str)]
        for text in texts:
            assert text.casefold() not in CONNECTIVES, emitted


def test_inventing_a_name_is_not_answered_from_a_connective_word() -> None:
    question = "Which Node.js library fuses the words 'dusk' and 'well' into one name?"
    assert interpret(question) is None


def test_python_role_is_read_from_a_reference_page_and_confirmed_by_the_index(
    settings: Settings,
) -> None:
    settings.enable_ask = True
    searches: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "en.wikipedia.org":
            searches.append(str(request.url.params["gsrsearch"]))
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "pageid": 1,
                                "title": "Wrangler (software)",
                                "extract": "Wrangler is a library for the Python programming "
                                "language that reads delimited tables.",
                                "fullurl": "https://en.wikipedia.org/wiki/Wrangler_(software)",
                            },
                            {
                                "pageid": 2,
                                "title": "Grapher (software)",
                                "extract": "Grapher is a plotting library for the Python "
                                "programming language.",
                                "fullurl": "https://en.wikipedia.org/wiki/Grapher_(software)",
                            },
                        ],
                        "searchinfo": {"totalhits": 2},
                    }
                },
            )
        assert request.url.host == "pypi.org"
        assert request.url.path == "/pypi/grapher/json"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "Grapher",
                    "summary": "Charts of every kind, quickly",
                    "home_page": "https://example.invalid/grapher",
                }
            },
        )

    with _app(settings, handler) as api:
        result = _ask(api, ROLE_REQUESTS[0][0])

    assert result["status"] == "complete"
    row = result["rows"][0]
    assert row["key"] == "Grapher"
    assert row["fields"]["summary"]["value"] == "Charts of every kind, quickly"
    # The topic, not a guessed project name, is what the reference search carries.
    assert searches == ["Python chart plotting"]


def test_framework_role_is_answered_from_the_ruby_catalog(settings: Settings) -> None:
    settings.enable_ask = True
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "rubygems.org"
        assert request.url.path == "/api/v1/search.json"
        queries.append(str(request.url.params["query"]))
        return httpx.Response(
            200,
            json=[
                {
                    "name": "webnote",
                    "info": "Notes in plain text.",
                    "project_uri": "https://example.invalid/gems/webnote",
                    "downloads": 5_000_000,
                },
                {
                    "name": "railform",
                    "info": "Complete web application framework with a router.",
                    "project_uri": "https://example.invalid/gems/railform",
                    "downloads": 900_000,
                },
                {
                    "name": "railform-cli",
                    "info": "Command line reader for the railform router.",
                    "project_uri": "https://example.invalid/gems/railform-cli",
                    "downloads": 12_000,
                },
            ],
        )

    with _app(settings, handler) as api:
        result = _ask(api, ROLE_REQUESTS[3][0])

    assert queries == ["web framework"]
    assert result["status"] == "complete"
    row = result["rows"][0]
    assert row["key"] == "railform"
    assert row["fields"]["url"]["value"] == "https://example.invalid/gems/railform"


def test_the_package_projects_actually_install_wins_over_an_interface(
    settings: Settings,
) -> None:
    settings.enable_ask = True

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "packagist.org"
        assert request.url.params["q"] == "logging"
        return httpx.Response(
            200,
            json={
                "total": 3,
                "results": [
                    {
                        "name": "acme/log-contract",
                        "description": "Common interface for logging libraries",
                        "downloads": 900_000_000,
                        "url": "https://example.invalid/packages/log-contract",
                    },
                    {
                        "name": "acme/journal",
                        "description": "Sends your logs to files and sockets",
                        "downloads": 500_000_000,
                        "url": "https://example.invalid/packages/journal",
                    },
                    {
                        "name": "acme/deprecator",
                        "description": "Deprecation notices with logging options",
                        "downloads": 700,
                        "url": "https://example.invalid/packages/deprecator",
                    },
                ],
            },
        )

    with _app(settings, handler) as api:
        result = _ask(api, ROLE_REQUESTS[4][0])

    assert result["status"] == "complete"
    row = result["rows"][0]
    assert row["key"] == "acme/journal"
    assert row["fields"]["summary"]["value"] == "Sends your logs to files and sockets"
    assert row["fields"]["url"]["value"] == "https://example.invalid/packages/journal"


def test_a_general_serialization_crate_is_not_a_format_specific_one(
    settings: Settings,
) -> None:
    settings.enable_ask = True
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "crates.io"
        seen.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "crates": [
                    {
                        "name": "quillform",
                        "id": "quillform",
                        "description": "A JSON serialization file format",
                        "downloads": 800_000,
                        "homepage": "https://example.invalid/quillform",
                    },
                    {
                        "name": "unifold",
                        "id": "unifold",
                        "description": "A generic serialization/deserialization framework",
                        "downloads": 300_000,
                        "homepage": "https://example.invalid/unifold",
                    },
                    {
                        "name": "bramble",
                        "id": "bramble",
                        "description": "A feed reader for podcasts",
                        "downloads": 1_200_000,
                    },
                ],
                "meta": {"total": 3},
            },
        )

    with _app(settings, handler) as api:
        result = _ask(api, ROLE_REQUESTS[2][0])

    assert seen[0]["q"] == "serialization" and seen[0]["sort"] == "downloads"
    assert result["status"] == "complete"
    row = result["rows"][0]
    assert row["key"] == "unifold"
    assert row["fields"]["url"]["value"] == "https://example.invalid/unifold"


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


@pytest.mark.parametrize(("question", "provider", "capability"), ROLE_REQUESTS)
def test_the_planned_route_never_reads_a_connective_as_a_project(
    registry: ProviderRegistry, question: str, provider: str, capability: str
) -> None:
    plan, route = decide(registry, PlanRequest(task=question))
    assert route is not None
    assert [(c.provider, c.capability) for c in plan.calls][:1] == [(provider, capability)]
    assert not any(c.capability.endswith(".get") for c in plan.calls)
