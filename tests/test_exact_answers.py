from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.questions import Report


def ask(settings, question, data):
    settings.enable_ask = True
    calls = []

    def publisher(req):
        calls.append(req)
        return httpx.Response(200, json=data)

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    ) as client:
        response = client.post("/v1/ask", json={"question": question})
        doc = Report.model_validate(response.raise_for_status().json())
    return doc, calls


@pytest.mark.parametrize("provided", [True, False])
def test_version_and_registry_handles_are_cited_without_maintainer_contacts(settings, provided):
    package = {"name": "seabird", "version": "1.7.8", "license": "MIT"}
    if provided:
        package["maintainers"] = [{"name": "birds-team", "email": "team@example.org"}]
    r, calls = ask(
        settings, "Who maintains the npm package seabird, and what is its newest version?", package
    )
    assert len(calls) == 1 and calls[0].url.host == "registry.npmjs.org"
    (row,) = r.rows
    assert "@" not in r.model_dump_json()
    assert row.fields["version"].path == "facts.version" and row.fields["version"].value == "1.7.8"
    if provided:
        assert r.status == "complete" and row.fields["maintainer_handles"].value == ["birds-team"]
    else:
        assert r.status == "partial" and "maintainer_handles" in row.gaps


def test_a_maintainer_address_in_a_name_field_is_not_a_handle(settings):
    package = {
        "name": "seabird",
        "maintainers": [{"name": "birds-team"}, {"name": "person@example.org"}],
    }
    r, _ = ask(settings, "Who maintains the npm package seabird?", package)
    assert "example.org" not in r.model_dump_json()
    assert r.status == "partial" and r.rows[0].fields["maintainer_handles"].value == ["birds-team"]


def test_zero_stars_and_false_archived_survive_a_repository_lookup(settings):
    data = {
        "full_name": "owner/project",
        "name": "project",
        "id": 132,
        "stargazers_count": 0,
        "archived": False,
    }
    r, calls = ask(settings, "How many stars does public repository owner/project have?", data)
    assert r.status == "complete" and len(calls) == 1
    assert r.rows[0].fields["stargazers_count"].value == 0
    assert r.rows[0].fields["archived"].value is False
    r, _ = ask(settings, "How many stars does public repository someone/project have?", data)
    assert r.status == "failed" and not r.rows


@pytest.mark.parametrize(
    "q",
    [
        "Show the private repository owner/project on GitHub.",
        "What is the current aviation weather for Seattle?",
        "Does the employee badge barcode 9999100011112 belong to me?",
    ],
)
def test_no_call_for_private_or_uncertain_keys(settings, q):
    result, calls = ask(settings, q, {})
    assert result.status in ("clarify", "unsupported")
    assert not calls and not result.sources


def test_missing_airport_is_a_reported_gap(settings):
    r, calls = ask(
        settings,
        "Current METAR for KSEA and EGLL",
        [
            {
                "icaoId": "EGLL",
                "temp": 0,
                "rawOb": "EGLL 211350Z",
                "reportTime": "2026-08-21T13:50:00Z",
            },
            {
                "icaoId": "KLAX",
                "temp": 14,
                "rawOb": "KLAX 211350Z",
                "reportTime": "2026-08-21T13:50:00Z",
            },
        ],
    )
    assert r.status == "partial" and len(calls) == 1
    (row,) = r.rows
    assert row.fields["temperature_c"].value == 0 and row.fields["title"].value == "METAR EGLL"
    assert any("KSEA" in reason for reason in r.coverage.limitations)


@pytest.mark.parametrize(
    "tags, complete",
    [
        (["en:vegetarian"], True),
        (["en:non-vegetarian"], True),
        (["en:vegetarian-status-unknown"], False),
        (["en:non-vegetarian", "en:vegetarian"], False),
        (["en:vegan"], False),
    ],
)
def test_a_dietary_label_is_never_inferred_from_missing_evidence(settings, tags, complete):
    product = {
        "status": 1,
        "product": {
            "code": "9274332420010",
            "product_name": "Soda",
            "ingredients_analysis_tags": tags,
        },
    }
    r, calls = ask(
        settings, "Is the drink with barcode 9274332420010 flagged as vegetarian?", product
    )
    assert len(calls) == 1 and calls[0].url.host == "world.openfoodfacts.org"
    assert r.rows[0].fields["ingredients_analysis_tags"].value == tags
    assert r.status == ("complete" if complete else "partial")
    assert ("vegetarian" in r.rows[0].gaps) == (not complete)


def test_food_record_must_have_the_requested_barcode(settings):
    data = {
        "status": 1,
        "product": {"code": "9274332420010", "product_name": "Soda", "ingredients_text": "Water"},
    }
    r, _ = ask(settings, "Show the listed ingredients of barcode 9274332420010.", data)
    assert r.rows[0].fields["ingredients_text"].value == "Water"
    r, _ = ask(settings, "Show the listed ingredients of barcode 9274332420003.", data)
    assert r.status == "failed" and not r.rows


def test_named_package_project_resolves_its_version(settings):
    info = {"version": "1.2.3", "name": "garden_tools", "requires_python": ">=3.10"}
    r, _ = ask(settings, "What does PyPI list for the garden-tools project?", {"info": info})
    assert r.status == "complete"
    assert r.rows[0].fields["version"].value == "1.2.3"
