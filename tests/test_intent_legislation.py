"""Parliamentary routing: exact filters, honest refusals, and no cross-domain hits.

Every accepted call is validated against the real registry, so a route whose
options the adapter would reject fails here rather than at answer time.  The
live examples at the end are opt-in: set PERGAMON_LIVE_PARLIAMENT=1 to run them
against the keyless public sources.
"""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents import Route
from pergamon.intents.legislation import ChamberFilter, interpret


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


def checked(route: Route | None) -> Route:
    assert route is not None
    outcomes = (route.calls, route.clarify, route.unsupported)
    assert sum(bool(value) for value in outcomes) == 1, route
    for item in [*route.calls, *route.alternatives]:
        assert json.loads(json.dumps(item.options)) == item.options
    return route


def validated(registry, question: str) -> Route:
    route = checked(interpret(question))
    assert route.kind == "lookup"
    for item in route.calls:
        registry.validate(item)
    return route


def one_call(registry, question: str):
    route = validated(registry, question)
    assert len(route.calls) == 1, question
    return route, route.calls[0]


@pytest.mark.parametrize(
    ("question", "provider", "capability", "options"),
    [
        ("Show the most recent bills before the Oireachtas", "ireland-oireachtas",
         "legislation.list", {"limit": 10}),
        ("Recent Irish legislation", "ireland-oireachtas", "legislation.list", {"limit": 10}),
        ("Who are the current members of the Oireachtas?", "ireland-oireachtas",
         "members.list", {"limit": 10}),
        ("Tell me about the MP Keir Starmer", "uk-parliament", "members.search",
         {"name": "Keir Starmer", "limit": 10}),
        ("UK Parliament member 4514", "uk-parliament", "members.get", {"member_id": 4514}),
        ("List the MEPs in the ninth parliamentary term", "eu-parliament", "meps.search",
         {"parliamentary_term": 9, "limit": 10}),
        ("List the MEPs for the 10th term", "eu-parliament", "meps.search",
         {"parliamentary_term": 10, "limit": 10}),
        ("List the members of the Canadian House of Commons", "canada-openparliament",
         "politicians.list", {"limit": 10}),
        ("How did Canada vote on 2026-12-08?", "canada-openparliament", "votes.list",
         {"date": "2026-12-08", "limit": 10}),
        ("How did the House of Commons of Canada vote on 8 December 2026?",
         "canada-openparliament", "votes.list", {"date": "2026-12-08", "limit": 10}),
        ("Find the MSP Angela Constance", "scotland-parliament", "members.search",
         {"query": "Angela Constance", "serving_only": True, "limit": 10}),
    ],
)
def test_supported_queries_bind_real_options(registry, question, provider, capability, options):
    route, call = one_call(registry, question)
    assert route.clarify is None and route.unsupported is None
    assert (call.provider, call.capability) == (provider, capability)
    assert call.options == options
    assert route.scope and route.alternatives == []


def test_former_member_ask_lifts_the_serving_filter(registry):
    _, call = one_call(registry, "Find the former MSP Angela Constance")
    assert call.options["serving_only"] is False
    assert call.options["query"] == "Angela Constance"


@pytest.mark.parametrize(
    ("question", "chamber", "capability", "field"),
    [
        ("Which TDs are in the Dáil?", "Dáil", "members.list", "houses"),
        ("Show recent Seanad divisions", "Seanad", "divisions.list", "house"),
    ],
)
def test_chamber_requests_use_a_typed_post_lookup_filter(
    registry, question, chamber, capability, field
):
    route = validated(registry, question)
    assert isinstance(route, ChamberFilter) and isinstance(route, Route)
    assert (route.chamber, route.record_field) == (chamber, field)
    (call,) = route.calls
    assert call.capability == capability
    assert call.options == {"limit": 50}
    assert "no chamber filter" in (route.scope or "")


@pytest.mark.parametrize(
    ("question", "reason"),
    [
        ("MEPs from Ireland", "member state"),
        ("Which MEP is Charles Goerens?", "by name"),
        ("MEPs in 2019", "by year"),
        ("Who is the MP for Holborn and St Pancras?", "constituencies"),
        ("Who is the MSP for Aberdeen?", "names only"),
        ("How did MPs vote on the assisted dying bill?", "members only"),
        ("How did the Dáil vote yesterday?", "date or subject"),
        ("Oireachtas bills about housing", "title, number or year"),
        ("Canada votes on Bill C-44", "sitting date only"),
        ("The Canadian Parliament bill tracker", "lists divisions, not bills"),
        ("Scottish Parliament bills on housing", "members only"),
        ("What bills passed in the Bundestag?", "No registered source"),
        ("Which members of the US Congress voted for the bill?", "No United States"),
        ("How did the MP Keir Starmer vote on the bill?", "individual voting records"),
        ("How did TD Mary Lou McDonald vote on the bill?", "individual voting records"),
    ],
)
def test_unsupported_filters_are_refused_not_broadened(registry, question, reason):
    route = checked(interpret(question))
    assert route.calls == [] and route.clarify is None
    assert reason in (route.unsupported or "")


@pytest.mark.parametrize(
    "question",
    [
        "How did parliament vote on the bill?",
        "How did the Senate vote?",
        "How did the Scottish and Irish parliaments vote?",
    ],
)
def test_material_input_is_asked_for(registry, question):
    route = checked(interpret(question))
    assert route.calls == [] and route.unsupported is None
    assert route.clarify and ("parliament" in route.clarify or "senate" in route.clarify)


def test_two_chambers_do_not_narrow_either(registry):
    route, call = one_call(registry, "Which bills are before the Dáil and the Seanad?")
    assert not isinstance(route, ChamberFilter)
    assert call.options == {"limit": 10}


@pytest.mark.parametrize(
    "question",
    [
        "",
        "   ",
        "https://api.oireachtas.ie/v1/legislation",
        "EIN 13-1684331",
        "What is the LEI of Nokia?",
        "Which companies are hiring MPs in Dublin?",
        "Find a job as a parliamentary assistant",
        "How many votes did the Chicago city council take?",
        "What is the weather in Dublin?",
        "What was Apple's revenue in Ireland?",
        "What did Keir Starmer say about housing?",
        "Who is Keir Starmer?",
        "How many members does the local club have?",
    ],
)
def test_other_domains_are_not_intercepted(question):
    assert interpret(question) is None


def test_options_stay_within_published_bounds(registry):
    for question in (
        "Tell me about the MP Keir Starmer",
        "Find the MSP Angela Constance",
        "Which TDs are in the Dáil?",
    ):
        route = validated(registry, question)
        assert route.limit is None or 1 <= route.limit <= 200
        assert len(route.calls) == 1


LIVE = os.environ.get("PERGAMON_LIVE_PARLIAMENT") == "1"


@pytest.mark.skipif(not LIVE, reason="live parliamentary proof is opt-in")
@pytest.mark.parametrize(
    ("question", "provider"),
    [
        ("Show the most recent bills before the Oireachtas", "ireland-oireachtas"),
        ("Show recent Seanad divisions", "ireland-oireachtas"),
        ("List the MEPs in the ninth parliamentary term", "eu-parliament"),
        ("List the members of the Canadian House of Commons", "canada-openparliament"),
        ("Find the MP Boris Johnson", "uk-parliament"),
    ],
)
def test_live_parliamentary_reads(question, provider):
    from pergamon.http import HttpGateway
    from pergamon.providers.factory import build_adapters
    from pergamon.registry import ProviderRegistry

    route = checked(interpret(question))
    assert route.calls, question
    settings = Settings(env="development", request_timeout_seconds=30)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))

    async def run():
        try:
            adapter, options = registry.validate(route.calls[0])
            result = await adapter.execute(route.calls[0].capability, options, request_id="live")
            return result
        finally:
            await http.close()

    result = asyncio.run(run())
    assert route.calls[0].provider == provider
    assert result.primitives, f"{provider} returned no primitives"
    assert result.source_urls
