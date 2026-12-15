"""Natural-language planning for the E-rate and hiring workflows.

Reproduces the open-source audit: a plain question must reach the matching
workflow with only the inputs the text actually supplies, a company tooling
move must never be answered from a hockey directory, and a hockey relocation
must keep reaching the team directory.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intents import entertainment
from pergamon.planning import PlanRequest, build_plan

ERATE_WINDOW = {
    "state": "TX",
    "funding_year": 2027,
    "start_date": "2026-12-08",
    "end_date": "2026-12-14",
}
MIGRATION_RESEARCH = {
    "topic": "workflow",
    "query": "hiring",
    "preview": True,
    "inputs": {
        "provider": "ashby",
        "board": "docplanner",
        "description": "HubSpot to Salesforce",
    },
}


@pytest.fixture(scope="module")
def registry():
    settings = Settings(env="development", min_host_interval_seconds=0, request_timeout_seconds=2)
    with TestClient(create_app(settings)) as api:
        yield api.app.state.registry


@pytest.fixture
def local(settings):
    def reject(request):
        pytest.fail(f"Unexpected network request during planning: {request.url}")

    settings.contact_email = None
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(reject), resolve_dns=False)
    ) as api:
        yield api


def plan(local, task: str, **payload: object) -> dict:
    return local.post("/v1/plan", json={"task": task, **payload}).raise_for_status().json()


def test_a_plain_erate_question_clarifies_with_the_named_state(local):
    result = plan(local, "Who asked for internet service in Texas?")
    assert result["route"] == "workflow" and result["workflow"]["name"] == "erate"
    assert result["workflow"]["status"] == "clarify" and result["question_status"] == "clarify"
    assert set(result["workflow"]["required"]) == {"funding_year", "start_date", "end_date"}
    assert result["calls"] == [] and "research" not in result["workflow"]
    assert result["guidance"].startswith("State TX is set.")
    assert "funding_year" in result["guidance"]


def test_a_full_erate_question_plans_the_recorded_window(local):
    result = plan(
        local,
        "Which Texas schools requested internet service for funding year 2027 "
        "between December 8 and 14, 2026?",
    )
    assert result["workflow"]["status"] == "ready" and result["question_status"] == "ready"
    assert result["workflow"]["research"]["inputs"] == {**ERATE_WINDOW, "page": 1}


@pytest.mark.parametrize(
    "task",
    [
        "Find Texas E-rate internet bids for FY2027 certified from 2026-12-08 "
        "through 2026-12-14.",
        "Find E-rate internet bids in TX for FY2027 certified from 2026-12-08 "
        "through 2026-12-14.",
    ],
)
def test_explicit_erate_prompts_extract_the_supplied_inputs(local, task):
    result = plan(local, task)
    assert result["route"] == "workflow" and result["workflow"]["name"] == "erate"
    assert result["workflow"]["status"] == "ready"
    assert result["workflow"]["research"]["inputs"] == {**ERATE_WINDOW, "page": 1}


@pytest.mark.parametrize("as_question", [False, True])
def test_the_audit_routes_hold_when_asked_as_a_question(local, as_question):
    asked = plan(local, "Who asked for internet service in Texas?", as_question=as_question)
    assert asked["route"] == "workflow" and asked["workflow"]["name"] == "erate"

    moved = plan(local, "Who’s moving from HubSpot to Salesforce?", as_question=as_question)
    assert moved["route"] == "workflow" and moved["workflow"]["name"] == "hiring"
    assert moved["workflow"]["status"] == "clarify" and moved["question_status"] == "clarify"
    assert set(moved["workflow"]["required"]) == {"provider", "board"}
    assert moved["calls"] == [] and moved["candidates"] == []
    assert "board URL" in moved["guidance"]


@pytest.mark.parametrize(
    "task",
    [
        'Search job descriptions for "HubSpot to Salesforce" '
        "on https://jobs.ashbyhq.com/docplanner",
        "Is Docplanner moving from HubSpot to Salesforce? "
        "Check https://jobs.ashbyhq.com/docplanner",
        'Find jobs at https://jobs.ashbyhq.com/docplanner that mention "HubSpot to Salesforce".',
    ],
)
@pytest.mark.parametrize("as_question", [False, True])
def test_job_ads_on_a_supported_board_plan_the_supplied_phrase(local, task, as_question):
    result = plan(local, task, as_question=as_question)
    assert result["route"] == "workflow" and result["workflow"]["name"] == "hiring"
    assert result["workflow"]["status"] == "ready" and result["question_status"] == "ready"
    assert result["workflow"]["research"] == MIGRATION_RESEARCH
    assert result["calls"] == [] and result["candidates"] == []


def test_erate_never_guesses_ambiguous_or_missing_inputs(local):
    ambiguous = plan(
        local,
        "Find E-rate internet bids in Texas and California for FY2027 "
        "certified from 2026-12-08 through 2026-12-14.",
    )
    assert ambiguous["workflow"]["status"] == "clarify"
    assert "state" in ambiguous["workflow"]["required"]

    years = plan(
        local,
        "Find E-rate internet bids in Texas for FY2027 and funding year 2028 "
        "certified from 2026-12-08 through 2026-12-14.",
    )
    assert "funding_year" in years["workflow"]["required"]

    undated = plan(local, "Which Oregon schools requested internet service for FY2027?")
    assert set(undated["workflow"]["required"]) == {"start_date", "end_date"}


def test_supplied_erate_inputs_win_over_the_named_state(local):
    result = plan(
        local,
        "Which Texas schools requested internet service for funding year 2027 "
        "between December 8 and 14, 2026?",
        inputs={"state": "CA"},
    )
    inputs = result["workflow"]["research"]["inputs"]
    assert inputs["state"] == "CA" and inputs["funding_year"] == 2027
    assert inputs["start_date"] == "2026-12-08" and inputs["end_date"] == "2026-12-14"


def test_a_geography_move_is_not_an_employer_workflow(local):
    result = plan(local, "Which companies are moving from California to Texas?")
    assert result["route"] != "workflow"
    assert "nhl" not in json.dumps(result).lower()


def test_a_general_internet_question_stays_unmatched_by_erate(local):
    assert plan(local, "Which country has the fastest internet?")["route"] != "workflow"


def test_the_direct_interpreter_never_answers_a_tooling_move_from_hockey(registry):
    route = entertainment.research_route("Who’s moving from HubSpot to Salesforce?")
    assert route is None

    request = PlanRequest(task="Who’s moving from HubSpot to Salesforce?")
    result = build_plan(registry, request, enable_ask=True)
    assert result.calls == []
    assert all(candidate.provider != "nhl" for candidate in result.candidates)


@pytest.mark.parametrize(
    "task",
    [
        "Which NHL franchise moved from Harbor Falls to Port Stanley?",
        "Which NHL team is moving from Quebec to Quebec City?",
    ],
)
def test_an_actual_hockey_relocation_still_reaches_the_team_directory(registry, task):
    result = build_plan(registry, PlanRequest(task=task, as_question=True), enable_ask=False)
    assert any(call.provider == "nhl" for call in result.calls)


def test_reversed_certification_dates_need_clarification(local):
    result = plan(local, "E-rate bids in TX FY2027 from 2026-12-14 through 2026-12-08")
    assert set(result["workflow"]["required"]) == {"start_date", "end_date"}


@pytest.mark.parametrize("as_question", [False, True])
def test_organization_requests_have_useful_next_steps(local, as_question):
    def ask(text):
        return plan(local, text, as_question=as_question)

    parent = ask("Who is GitHub’s direct accounting parent?")
    assert parent["workflow"]["research"]["inputs"] == {"legal_name": "GitHub"}
    award = ask("Who received NASA award 80LARC21CA006?")
    assert award["calls"][0]["provider"] == "usaspending"
    assert award["calls"][0]["options"]["query"] == "80LARC21CA006"
    headcount = ask("How many people work at Stripe?")
    assert not headcount["calls"] and "headcount" in headcount["guidance"]
    watch = ask("Show me what changed for the companies in this CSV.")
    assert not watch["calls"] and "/ask/watch.html" in watch["guidance"]
