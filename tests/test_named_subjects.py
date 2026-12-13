"""Exercise disambiguation at the shared preview surface."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.intent import boundary, interpret
from pergamon.mappers_government import _gleif_organization


@pytest.mark.parametrize(
    "task",
    [
        "What is the temperature in Cambridge?",
        "Give me the coordinates of Hamilton.",
        "Compare Portugal and Belgium in 2007.",
        "Can you convert euros to dollars at today's exchange rate?",
        "Which posts are on their Lever careers page?",
        "How much income did the nonprofit called Glass Harbour report?",
        "Show the gallery record for the sculpture titled Sunrise.",
    ],
)
def test_requests_for_a_specific_fact_need_the_subject_or_a_measure(task):
    route = interpret(task)
    assert route and route.clarify and not route.calls


@pytest.mark.parametrize(
    "task",
    [
        "What is the weather in Cambridge, Massachusetts?",
        "Give me the coordinates of Hamilton, New Zealand.",
        "What is the meaning of the word 'existence'?",
        "What is the rating of the funniest podcast on the published chart?",
        "How many Australian dollars per euro on 20 March 2014?",
        "What is the revenue of the charity with EIN 12-3456789 in 2019?",
    ],
)
def test_qualified_lookups_are_not_rejected_by_the_offline_gate(task):
    assert boundary(task) is None


@pytest.mark.parametrize(
    "task",
    [
        "Show me live road traffic near the highway.",
        "Compose a story about a winter storm.",
        "Can you draw a picture of the Golden Gate Bridge?",
        "Find a flatmate in Devon.",
        "What is the purpose of human existence?",
        "What is our company balance in the bank?",
        f"What is the weather forecast in Oslo for June {date.today().year + 3}?",
    ],
)
def test_unavailable_requests_do_not_reach_incidental_indexes(task):
    result = interpret(task)
    assert result and result.unsupported and not result.calls


def test_research_repository_and_named_register_win_over_generic_discovery():
    with TestClient(create_app(Settings(_env_file=None, enable_ask=True))) as client:
        for question, target in [
            ("Find the Figshare dataset on urban transport with its DOI.", "datacite"),
            (
                "What NTEE code is on file for the nonprofit North Pines in Oregon?",
                "propublica-nonprofits",
            ),
            (
                "In the Norwegian business register, what legal form does Solhaven AS have?",
                "brreg-enhetsregisteret",
            ),
        ]:
            result = client.post("/v1/ask", json={"question": question, "preview": True})
            data = result.raise_for_status().json()
            assert data["calls"] and data["calls"][0]["provider"] == target, data
            assert not data["sources"]


@pytest.mark.parametrize(
    ("country", "number", "expected"),
    [("FR", "732 829 320", "732829320"), ("FR", "732 829 321", None), ("NO", "732 829 320", None)],
)
def test_french_commercial_register_numbers_need_the_jurisdiction_and_checksum(
    country,
    number,
    expected,
):
    organization = _gleif_organization(
        "gleif",
        {
            "id": "00000000000000000001",
            "attributes": {
                "entity": {
                    "legalName": {"name": "Example Holdings"},
                    "jurisdiction": country,
                    "registeredAt": {"id": "RA000192"},
                    "registeredAs": number,
                }
            },
        },
    )
    assert organization.identifiers.get("siren") == expected
