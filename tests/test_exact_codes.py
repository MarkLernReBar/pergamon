"""Offline tests for explicit identifier routing: barcodes, repositories, METAR.

Every accepted call is validated against the real registry schema, so a route
whose options an adapter would reject fails here rather than at answer time.
The registry is built with a transport that rejects requests: nothing in this
module reaches the network.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents.exact_codes import CodeQuery, interpret


@pytest.fixture(scope="module")
def registry():
    def reject(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected network call: {request.url}")

    app = create_app(
        Settings(env="development", min_host_interval_seconds=0, request_timeout_seconds=2),
        http_transport=httpx.MockTransport(reject),
        resolve_dns=False,
    )
    yield app.state.registry
    asyncio.run(app.state.http.close())
    asyncio.run(app.state.cache.close())


def checked(route: CodeQuery | None, registry) -> CodeQuery:
    assert route is not None
    assert isinstance(route, CodeQuery)
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    for record in [*route.calls, *route.alternatives]:
        adapter = registry.get(record.provider)
        adapter.capability(record.capability).input_model.model_validate(record.options)
    return route


def sole_call(route: CodeQuery, capability: str) -> tuple[str, dict[str, object]]:
    assert route.calls, route
    assert len(route.calls) == 1, [call.capability for call in route.calls]
    record = route.calls[0]
    assert record.capability == capability, record.capability
    return record.provider, dict(record.options)


@pytest.mark.parametrize(
    ("question", "provider", "capability", "options", "kind"),
    (
        (
            "What food product has barcode 3017620422003?",
            "openfoodfacts",
            "products.get",
            {"barcode": "3017620422003"},
            "product_barcode",
        ),
        (
            "Read the nutrition information for EAN 8712566321234",
            "openfoodfacts",
            "products.get",
            {"barcode": "8712566321234"},
            "product_barcode",
        ),
        (
            "Which beauty product has barcode 3600541251112?",
            "openbeautyfacts",
            "products.get",
            {"barcode": "3600541251112"},
            "product_barcode",
        ),
        (
            "Look up the cosmetics record for UPC 012345678905",
            "openbeautyfacts",
            "products.get",
            {"barcode": "012345678905"},
            "product_barcode",
        ),
        (
            "GTIN 01234567890500 nutrition",
            "openfoodfacts",
            "products.get",
            {"barcode": "01234567890500"},
            "product_barcode",
        ),
        (
            "How many stars does psf/requests have?",
            "github",
            "repos.get",
            {"owner": "psf", "repo": "requests"},
            "repository",
        ),
        (
            "What licence does astral-sh/uv use?",
            "github",
            "repos.get",
            {"owner": "astral-sh", "repo": "uv"},
            "repository",
        ),
        (
            "Show the repository details for octocat/Hello-World",
            "github",
            "repos.get",
            {"owner": "octocat", "repo": "Hello-World"},
            "repository",
        ),
        (
            "Current METAR for KSEA",
            "aviationweather",
            "metar.current",
            {"stations": "KSEA"},
            "metar_station",
        ),
        (
            "Airport weather at KSFO and KSEA now",
            "aviationweather",
            "metar.current",
            {"stations": "KSEA,KSFO"},
            "metar_station",
        ),
        (
            "What are the current aerodrome conditions at EGLL?",
            "aviationweather",
            "metar.current",
            {"stations": "EGLL"},
            "metar_station",
        ),
        (
            "Do you have the current airport weather observations for CYVR?",
            "aviationweather",
            "metar.current",
            {"stations": "CYVR"},
            "metar_station",
        ),
    ),
)
def test_explicit_identifier_plans_one_typed_read(
    question: str, provider: str, capability: str, options: dict[str, object], kind: str, registry
) -> None:
    route = checked(interpret(question), registry)
    found_provider, found_options = sole_call(route, capability)
    assert found_provider == provider
    assert found_options == options
    assert route.identifier_kind == kind
    assert route.identifier
    assert route.clarify is None and route.unsupported is None


@pytest.mark.parametrize(
    ("question", "expected"),
    (
        ("Barcode 012345678905: is it food or cosmetics?", "food products or cosmetics"),
        ("What is barcode 012345678905?", "food products or cosmetics"),
        ("Show the stars for psf/requests and astral-sh/uv", "owner/repository pair"),
        ("Current METAR for the airport", "four-letter ICAO station code"),
        ("Airport weather at Seattle-Tacoma", "four-letter ICAO station code"),
        ("Find GitHub repositories about web frameworks", "owner/repository"),
        ("How many stars does the requests repository have?", "owner/repository"),
        ("Find GitHub repositories for the pandas project", "owner/repository"),
    ),
)
def test_ambiguous_requests_ask_for_the_missing_identifier(
    question: str, expected: str, registry
) -> None:
    route = checked(interpret(question), registry)
    assert route.calls == []
    assert route.clarify is not None
    assert expected in route.clarify
    assert route.unsupported is None


@pytest.mark.parametrize(
    ("question", "expected"),
    (
        (
            "Show my private repositories on GitHub",
            "Only public repository metadata is read",
        ),
        (
            "What was the METAR at KSEA yesterday?",
            "Only current METAR observations are read",
        ),
        (
            "METAR forecast for KSEA",
            "Only current METAR observations are read",
        ),
    ),
)
def test_unserved_or_unsafe_requests_are_refused(question: str, expected: str, registry) -> None:
    route = checked(interpret(question), registry)
    assert route.calls == []
    assert route.unsupported is not None
    assert expected in route.unsupported
    assert route.clarify is None


@pytest.mark.parametrize(
    "question",
    (
        "https://github.com/psf/requests",
        "List the commits in psf/requests",
        "Read the readme of psf/requests",
        "Who is the GitHub user octocat?",
    ),
)
def test_urls_and_broader_github_requests_defer_to_discovery(question: str, registry) -> None:
    assert interpret(question) is None


def test_metar_question_with_safety_wording_still_returns_current_metar(registry) -> None:
    route = checked(interpret("Is it safe to fly in this weather at KSEA?"), registry)
    provider, options = sole_call(route, "metar.current")
    assert provider == "aviationweather"
    assert options == {"stations": "KSEA"}


@pytest.mark.parametrize(
    "question",
    (
        "What is the weather in Seattle?",
        "Book a flight from KSEA",
        "What does src/pergamon contain?",
        "How many stars does the sun have?",
        "How many stars does the requests library have?",
        "Scan my employee badge barcode 99887766",
        "Order 99887766 tracking barcode",
        "ISBN 9783161484100 nutrition",
        "CIK 0000320193",
        "What is barcode 1234?",
        "",
    ),
)
def test_unrelated_or_private_identifiers_are_not_claimed(question: str, registry) -> None:
    assert interpret(question) is None, checked(interpret(question), registry)


def test_routes_never_carry_network_or_advice_text() -> None:
    for question in (
        "Current METAR for KSEA",
        "What food product has barcode 3017620422003?",
        "How many stars does psf/requests have?",
    ):
        route = interpret(question)
        assert route is not None
        assert route.alternatives == []
        for record in route.calls:
            assert record.provider in {"aviationweather", "openfoodfacts", "github"}
        scope = route.scope or ""
        assert not any(word in scope.casefold() for word in ("advice", "safe to", "recommend"))
