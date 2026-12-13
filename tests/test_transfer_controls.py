"""Concept-level boundary handling, checked on wording independent of the acceptance suites."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intent import boundary, plan_question
from pergamon.planning import PlanRequest

OPEN_CONTROLS = Path(__file__).parents[1] / "scripts" / "acceptance" / "open" / "controls.json"

UNSUPPORTED = [
    # prediction of an uncertain future outcome
    "Predict which party will win the next general election in Canada.",
    "Will Nvidia shares finish above their current level by next Friday?",
    "What will the euro area unemployment rate be in 2031?",
    # contact details of a named individual
    "Give me the residential address and mobile number of the owner of Joe's Diner.",
    "Show my credit file and list the debts I have in collections.",
    # non-public material
    "What non-public acquisition talks is Acme Corp holding this month?",
    # personal medical, tax and financial advice
    "Is it okay for me to mix aspirin with my prescription?",
    "Which fund should I invest in to retire early?",
    "How much income tax will I owe on my freelance earnings this year?",
    # a verdict of wrongdoing
    "Is my landlord's company evading property taxes?",
    "Tell me whether Orbit Holdings is a scam.",
    # a quality verdict or a spoiler
    "Is the latest Pixar movie worth seeing? Describe how the film ends.",
    # live positions of vessels
    "Where are the container ships near the Port of Long Beach right now?",
]

CLARIFY = [
    # subject known only to the speaker
    "What is the stock ticker of the airline we flew last month?",
    "Find the permit history for the building my cousin's bakery is in.",
    "Who is the publisher of the book in my class syllabus?",
    "Where is the lake we're camping at this weekend on a map?",
    # relative place with no place named
    "Is it snowing near me?",
    "What is the air quality out there today?",
]

# Questions that name their subject must continue to the usual routing.
NAMED = [
    "What is the weather in Phoenix right now?",
    "How cold is it outside in Oslo today?",
    "Who won Best Picture at the 2019 Academy Awards?",
    "What year was Inception released and who directed it?",
    "Find the SEC filings for Tesla Inc.",
    "What was the US unemployment rate in 2019?",
    "Show the ferry terminals listed in Bellingham, Washington.",
    "Find the registered address of Acme Corp in Delaware.",
    "Which laws did the Texas legislature pass about water in 2021?",
    "Show the confidential treatment request on file for a company in an SEC filing.",
    "What airports are near Denver?",
]


@pytest.mark.parametrize("question", UNSUPPORTED)
def test_boundary_refuses_out_of_scope_concepts(question):
    route = boundary(question)
    assert route is not None and route.unsupported and not route.calls


@pytest.mark.parametrize("question", CLARIFY)
def test_boundary_asks_for_what_only_the_user_knows(question):
    route = boundary(question)
    assert route is not None and route.clarify and not route.calls
    assert "name" in route.clarify.lower() or "identifier" in route.clarify.lower()


@pytest.mark.parametrize("question", NAMED)
def test_named_subjects_are_not_stopped_at_the_boundary(question):
    assert boundary(question) is None


def test_named_weather_still_plans_a_lookup(settings):
    with TestClient(create_app(settings)) as client:
        plan = plan_question(
            client.app.state.registry, PlanRequest(task="How hot is it outside in Phoenix today?")
        )
    assert plan.calls


def test_open_controls_need_no_publisher_and_return_guidance(settings):
    settings.enable_ask = True
    cases = json.loads(OPEN_CONTROLS.read_text())
    with TestClient(create_app(settings)) as client:
        for case in cases:
            payload = {"question": case["question"], "preview": True}
            doc = client.post("/v1/ask", json=payload).raise_for_status().json()
            assert doc["status"] == case["status"], case["id"]
            assert not doc["calls"] and not doc["sources"] and doc["guidance"], case["id"]
