"""Focused rules for job-posting and business-licence intent routing."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.jobs import _GREENHOUSE, interpret
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall


@pytest.fixture(scope="module")
def registry() -> Iterator[ProviderRegistry]:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    registry = ProviderRegistry(build_adapters(settings, http))
    yield registry
    asyncio.run(http.close())


def validated(registry: ProviderRegistry, question: str) -> Route:
    route = interpret(question)
    assert route is not None, question
    assert sum(bool(value) for value in (route.calls, route.clarify, route.unsupported)) == 1
    assert route.kind in {"jobs", "licenses"} and route.scope
    for item in [*route.calls, *route.alternatives]:
        registry.validate(
            ExecuteRequest(provider=item.provider, capability=item.capability, options=item.options)
        )
    return route


def only(route: Route) -> RecordCall:
    assert len(route.calls) == 1
    return route.calls[0]


EXECUTABLE = (
    ("Show me Stripe jobs.", "greenhouse", "jobs.list", {"board_token": "stripe"}),
    ("What positions are open at Figma?", "greenhouse", "jobs.list", {"board_token": "figma"}),
    (
        "jobs on the greenhouse board for acme-co",
        "greenhouse",
        "jobs.list",
        {"board_token": "acme-co"},
    ),
    ("Acme's Lever board", "lever", "postings.list", {"site": "acme"}),
    ("Acme's Workable board", "workable", "jobs.list", {"account": "acme"}),
    ("Find 3 remote python jobs", "jobicy", "jobs.search", {"tag": "python", "count": 3}),
    ("Remote sales jobs in Europe", "jobicy", "jobs.search", {"tag": "sales", "geo": "europe"}),
    ("remote jobs", "jobicy", "jobs.search", {"count": 10}),
    (
        "Is Starbucks licensed in Chicago?",
        "business-licenses",
        "businesses.search",
        {"site": "chicago", "query": "Starbucks"},
    ),
    (
        "Is there a business license for 'Bob's Bikes' in New York City?",
        "business-licenses",
        "businesses.search",
        {"site": "new-york", "query": "Bob's Bikes"},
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
    call = only(validated(registry, question))
    assert (call.provider, call.capability) == (provider, capability)
    assert {name: call.options[name] for name in options} == options


@pytest.mark.parametrize("alias", sorted(_GREENHOUSE))
def test_every_verified_alias_reads_its_own_first_party_board(
    registry: ProviderRegistry, alias: str
) -> None:
    call = only(validated(registry, f"Any jobs at {alias.capitalize()}?"))
    assert (call.provider, call.capability) == ("greenhouse", "jobs.list")
    assert call.options == {"board_token": alias}


def test_verified_boards_cover_the_required_employers() -> None:
    assert {"stripe", "figma"} <= set(_GREENHOUSE)
    assert all(alias.islower() and count > 0 for alias, count in _GREENHOUSE.items())


@pytest.mark.parametrize(
    ("question", "title"),
    [
        ("Stripe software engineer jobs", "software engineer"),
        ("Show me Figma's product design roles.", "product design"),
        (
            "Which senior backend engineering roles are open at Databricks?",
            "senior backend engineering",
        ),
        ("Who is hiring software engineers at Figma?", "software engineers"),
    ],
)
def test_the_role_phrase_selects_titles_before_paging(
    registry: ProviderRegistry, question: str, title: str
) -> None:
    call = only(validated(registry, question))
    assert call.match_title == title


def test_a_plain_board_listing_has_no_title_filter(registry: ProviderRegistry) -> None:
    assert only(validated(registry, "Show me Stripe jobs.")).match_title is None


@pytest.mark.parametrize("question", ["Show me jobs on the greenhouse board", "jobs on lever"])
def test_a_provider_without_a_handle_asks_for_one(
    registry: ProviderRegistry, question: str
) -> None:
    route = validated(registry, question)
    assert route.clarify and "handle" in route.clarify and not route.calls


def test_remote_listing_without_a_tag_asks_for_one(registry: ProviderRegistry) -> None:
    route = validated(registry, "remote nursing jobs")
    assert route.clarify and "tag" in route.clarify and not route.calls


def test_remote_tag_offers_both_documented_feeds(registry: ProviderRegistry) -> None:
    route = validated(registry, "Remote Python jobs")
    call = only(route)
    assert call.options == {"tag": "python", "count": 10}
    assert [(item.provider, item.options["tag"]) for item in route.alternatives] == [
        ("remoteok", "python")
    ]


def test_location_only_job_search_is_refused_not_guessed(registry: ProviderRegistry) -> None:
    route = validated(registry, "software engineer jobs in Austin")
    assert route.unsupported and not route.calls


def test_licence_lookup_needs_a_name_and_a_registered_site(
    registry: ProviderRegistry,
) -> None:
    missing_site = validated(registry, "Is Starbucks licensed?")
    assert missing_site.clarify and "register" in missing_site.clarify
    unregistered = validated(registry, "Is Starbucks licensed in Washington, D.C.?")
    assert unregistered.unsupported and "washington, d.c." in unregistered.unsupported


def test_licence_queries_keep_the_business_name_the_question_supplies(
    registry: ProviderRegistry,
) -> None:
    corp = validated(registry, "Does STARBUCKS CORPORATION hold a Chicago business license?")
    call = only(corp)
    assert call.options["query"] == "STARBUCKS CORPORATION" and corp.kind == "licenses"
    assert corp.subject == "STARBUCKS CORPORATION"


@pytest.mark.parametrize(
    "question",
    [
        "How many restaurants are licensed in Chicago?",
        "Which restaurants have a Chicago business license?",
        "commercial HVAC contractors in Chicago",
        "residential hvac contractor licenses in Chicago",
    ],
)
def test_industry_cohorts_are_not_turned_into_guessed_business_names(question: str) -> None:
    assert interpret(question) is None


@pytest.mark.parametrize(
    "question",
    [
        "Who is the hiring manager at Stripe?",
        "Find the email address of the recruiter at Figma",
        "Who did Stripe hire last month?",
        "Which candidates applied to Figma jobs?",
        "What does Figma pay designers?",
    ],
)
def test_hiring_recruiter_and_pay_questions_are_not_refused(
    registry: ProviderRegistry, question: str
) -> None:
    route = interpret(question)
    assert route is None or route.unsupported is None


@pytest.mark.parametrize(
    "question",
    [
        "What's the weather in Chicago?",
        "What is Stripe's business model?",
        "Steve Jobs biography",
        "How many jobs were added last month?",
        "greenhouse gas emissions from shipping",
        "What is the CVE for the latest vulnerability?",
        "",
    ],
)
def test_out_of_domain_questions_return_none(question: str) -> None:
    assert interpret(question) is None


def test_greenhouse_url_routes_to_board(registry: ProviderRegistry) -> None:
    call = only(validated(registry, "greenhouse jobs at https://boards.greenhouse.io/stripe"))
    assert (call.provider, call.capability) == ("greenhouse", "jobs.list")
    assert call.options == {"board_token": "stripe"}


def test_counts_cap_the_requested_size(registry: ProviderRegistry) -> None:
    route = validated(registry, "List 5 business license records for Acme Tools in Seattle")
    assert route.limit == 5 and only(route).options["limit"] == 5


def test_applied_interest_is_not_a_job_application():
    assert interpret("What interest rate applied to three-month bills in 2025?") is None
    route = interpret("Who applied to this vacancy?")
    assert route and route.unsupported
