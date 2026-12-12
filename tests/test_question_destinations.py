from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.questions import AskRequest, Coverage, Report
from pergamon.research import RecordCall, SourceResult
from pergamon.run import Run


@pytest.mark.parametrize(
    ("question", "providers"),
    [
        (
            "What is the current temperature in US ZIP code 02139?",
            {"zippopotam", "photon", "openmeteo"},
        ),
        ("Which charity holds EIN 53-0196605?", {"propublica-nonprofits"}),
        (
            "Find active commercial HVAC contractors in Chicago, identify the legal operators, "
            "determine which have received government contracts, check which are hiring, "
            "and deliver a deduplicated dataset with supporting evidence.",
            {"socrata", "usaspending", "employer-pages"},
        ),
        ("Find active commercial HVAC contractors in Chicago", {"socrata"}),
        (
            "Find datasets about gardens in Paris",
            {"portal-opendata-paris-fr", "wikidata"},
        ),
        ("What is the current temperature?", set()),
    ],
)
def test_preview_names_all_potential_publishers_without_requesting_records(
    settings, question, providers
):
    settings.enable_ask = True
    with TestClient(create_app(settings)) as client:
        response = client.post("/v1/ask", json={"question": question, "preview": True})
    report = response.raise_for_status().json()
    assert report["status"] == ("preview" if providers else "clarify")
    assert report["sources"] == []
    assert set(report["coverage"]["possible_providers"]) == providers


@pytest.mark.asyncio
async def test_unannounced_followup_never_reaches_the_gateway():
    request = AskRequest(question="Find the temperature")
    report = Report(
        status="preview",
        question=request.question,
        recipe=request,
        guidance="",
        coverage=Coverage(scope="Postal code", possible_providers=["zippopotam"]),
    )
    run = Run(None, request, report, "test")
    unexpected = RecordCall(provider="openmeteo", capability="forecast.get")
    assert await run.read(unexpected, 1) == []
    assert not report.sources
    assert run.incomplete and "openmeteo" in json.dumps(report.coverage.limitations)


def test_saved_report_cannot_mislabel_a_used_provider_as_out_of_scope():
    question = "Find the temperature"
    old = Report(
        status="empty",
        question=question,
        recipe=AskRequest(question=question),
        guidance="",
        coverage=Coverage(scope="Postal code"),
        sources=[
            SourceResult(
                call=RecordCall(provider="openmeteo", capability="forecast.get"), status="empty"
            )
        ],
    )
    saved = old.model_dump(exclude_none=True)
    assert Report.model_validate(saved).coverage.possible_providers is None
    saved["coverage"]["possible_providers"] = ["zippopotam"]
    with pytest.raises(ValueError, match="declared provider list"):
        Report.model_validate(saved)
