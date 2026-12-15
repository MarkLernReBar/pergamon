"""Hiring boards filtered by a phrase in the full job description."""

from __future__ import annotations

import csv
import io
import json

import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.description_match import search_description
from pergamon.workflow_models import parse_workflow_request
from pergamon.workflows import list_workflows

RUN = "/v1/workflows/run"
EXPORT = "/v1/workflows/export"
HIRING = {"workflow": "hiring", "inputs": {"provider": "ashby", "board": "sample"}}

# One phrase hit, one miss, and one listing that publishes no description at all.
JOBS = [
    {
        "id": "1",
        "title": "Integration Engineer",
        "jobUrl": "https://jobs.example/1",
        "descriptionHtml": "<p>You will lead our HubSpot to Salesforce migration planned for "
        "mid-2027.</p>",
    },
    {
        "id": "2",
        "title": "Integration Engineer II",
        "jobUrl": "https://jobs.example/2",
        "descriptionHtml": "<p>You will keep our CRM data clean.</p>",
    },
    {"id": "3", "title": "Receptionist", "jobUrl": "https://jobs.example/3"},
]


def api(settings, handler) -> TestClient:
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def ashby(request: httpx.Request) -> httpx.Response:
    assert request.url.host == "api.ashbyhq.com"
    return httpx.Response(200, json={"jobs": [dict(job) for job in JOBS]})


def test_description_hash_stays_stable_without_the_new_filter() -> None:
    # The digests below were produced before the description filter existed. A stored
    # hiring or monitor report must keep validating against them when no phrase is set.
    stored = {"workflow": "hiring", "inputs": {"provider": "greenhouse", "board": "stripe"}}
    call = {
        "provider": "greenhouse",
        "capability": "jobs.list",
        "options": {"board_token": "stripe", "include_content": False},
    }
    assert parse_workflow_request(stored).query_hash() == (
        "1679f01df52ed41ce33e947b506ad8f551b71e27e53389f373039cf286b0fd52"
    )
    monitor = {"workflow": "monitor", "inputs": {"calls": [call]}}
    assert parse_workflow_request(monitor).query_hash() == (
        "d430ce91908f0200cdb171886d58a92c9456fbd12359c948cdc505e6fa4d634d"
    )


def test_preview_and_export_carry_the_description_filter_and_evidence(settings) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return ashby(request)

    with api(settings, handler) as client:
        preview = (
            client.post(
                RUN,
                json={
                    **HIRING,
                    "inputs": {**HIRING["inputs"], "description": " hubspot  to  SALESFORCE "},
                    "preview": True,
                },
            )
            .raise_for_status()
            .json()
        )
        assert preview["status"] == "preview"
        call = preview["calls"][0]
        assert call["match_description"] == "hubspot  to  SALESFORCE"
        assert call["options"] == {"board_name": "sample"}
        assert not requests

        run = (
            client.post(
                RUN,
                json={
                    **HIRING,
                    "inputs": {**HIRING["inputs"], "description": " hubspot  to  SALESFORCE "},
                },
            )
            .raise_for_status()
            .json()
        )
        assert len(requests) == 1 and len(run["rows"]) == 1
        row = run["rows"][0]
        assert row["key"] == "ashby:1"
        quote = row["fields"]["description_match"]
        assert "HubSpot to Salesforce migration" in quote["value"]
        assert quote["value"].startswith("You will lead")
        citation = quote["source"]
        source = run["sources"][citation]
        assert source["provenance"]["source_urls"] == [
            "https://api.ashbyhq.com/posting-api/job-board/sample"
        ]
        assert source["matched_records"] == 1
        assert source["incomplete"] and source["unsearched"] == 1
        assert source["limitations"] == (
            "The phrase was checked in 2 of 3 listings. The rest expose no description."
        )
        assert not run["coverage"]["exhaustive"]
        assert run["coverage"]["total"] == 1
        assert (
            "hubspot to salesforce" in run["rows"][0]["fields"]["description"]["value"].casefold()
        )

        export = client.post(EXPORT, json=run)
        assert export.status_code == 200 and export.headers["X-Pergamon-Status"] == "partial"
        rows = list(csv.DictReader(io.StringIO(export.text)))
        assert len(rows) == 1 and rows[0]["description_match"] == quote["value"]
        assert (
            json.loads(rows[0]["field_sources"])["description_match"]["path"]
            == "facts.description_match"
        )


def test_description_scope_and_continuation_paging(settings) -> None:
    with api(settings, ashby) as client:
        run = (
            client.post(
                RUN,
                json={**HIRING, "inputs": {**HIRING["inputs"], "description": "our"}, "limit": 1},
            )
            .raise_for_status()
            .json()
        )
        assert len(run["rows"]) == 1 and run["rows"][0]["key"] == "ashby:1"
        source = run["sources"][0]
        assert source["matched_records"] == 2
        assert source["incomplete"] and source["unsearched"] == 1
        assert "2 of 3" in source["limitations"] and "no description" in source["limitations"]
        assert not run["coverage"]["exhaustive"]
        assert run["coverage"]["total"] == 2
        assert "our HubSpot" in run["rows"][0]["fields"]["description_match"]["value"]
        next_call = source["next_call"]
        assert next_call["start"] == 1 and next_call["match_description"] == "our"

        # The continuation pages the matched window, still filtered and still quoted.
        followed = client.post("/v1/records", json={"calls": [next_call], "limit": 1})
        assert followed.status_code == 200
        follow_source = followed.json()["sources"][0]
        assert [r["id"] for r in follow_source["records"]] == ["ashby:2"]
        assert "our CRM data" in follow_source["records"][0]["facts"]["description_match"]


def test_refresh_never_reports_unsearchable_listings_as_removed(settings) -> None:
    changed = [JOBS[1], JOBS[2], {**JOBS[0], "id": "4", "title": "Migration Lead"}]
    pages = iter([JOBS, changed])

    def changing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jobs": [dict(job) for job in next(pages)]})

    with api(settings, changing) as client:
        run = (
            client.post(
                RUN,
                json={**HIRING, "inputs": {**HIRING["inputs"], "description": "our"}, "limit": 1},
            )
            .raise_for_status()
            .json()
        )
        assert run["rows"][0]["key"] == "ashby:1"
        second = (
            client.post(
                RUN,
                json={
                    **HIRING,
                    "inputs": {**HIRING["inputs"], "description": "our"},
                    "limit": 1,
                    "previous": run["snapshot"],
                },
            )
            .raise_for_status()
            .json()
        )
        assert second["rows"][0]["key"] == "ashby:2"
        assert second["changes"]["added"] == ["ashby:2"] and second["changes"]["removed"] == []
        assert second["changes"]["unobserved"] == ["ashby:1"]
        export = client.post(EXPORT, json=second)
        assert export.status_code == 200


def test_title_and_description_intersect_and_greenhouse_fetches_content_only_when_needed(
    settings,
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params.get("content", ""))
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "id": 1,
                        "title": "Data Engineer",
                        "content": "<p>Migrate HubSpot to Salesforce.</p>",
                    },
                    {
                        "id": 2,
                        "title": "Analyst",
                        "content": "<p>Migrate HubSpot to Salesforce.</p>",
                    },
                    {"id": 3, "title": "Data Engineer", "content": "<p>Build dashboards.</p>"},
                ]
            },
        )

    inputs = {"provider": "greenhouse", "board": "sample"}
    with api(settings, handler) as client:
        plain = (
            client.post(RUN, json={"workflow": "hiring", "inputs": inputs})
            .raise_for_status()
            .json()
        )
        assert calls[-1] == "false"
        assert len(plain["rows"]) == 3
        both = (
            client.post(
                RUN,
                json={
                    "workflow": "hiring",
                    "inputs": {
                        **inputs,
                        "title": "Data Engineer",
                        "description": "HubSpot to Salesforce",
                    },
                },
            )
            .raise_for_status()
            .json()
        )
        assert calls[-1] == "true"
        assert [row["key"] for row in both["rows"]] == ["greenhouse:1"]
        assert "HubSpot to Salesforce" in both["rows"][0]["fields"]["description_match"]["value"]
        assert both["coverage"]["total"] == 1 and both["coverage"]["exhaustive"]

        empty = (
            client.post(
                RUN,
                json={
                    "workflow": "hiring",
                    "inputs": {**inputs, "description": "never printed anywhere"},
                },
            )
            .raise_for_status()
            .json()
        )
        assert empty["status"] == "empty" and not empty["rows"]
        source = empty["sources"][0]
        assert source["matched_records"] == 0 and not source["incomplete"]
        assert empty["coverage"]["total"] == 0 and empty["coverage"]["exhaustive"]


def test_a_board_without_descriptions_reports_the_phrase_as_unchecked(settings) -> None:
    call = {
        "provider": "greenhouse",
        "capability": "jobs.list",
        "options": {"board_token": "bare"},
        "match_description": "anything",
    }
    evidence = {"calls": [call], "limit": 3}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["content"] == "false"
        return httpx.Response(
            200, json={"jobs": [{"id": 1, "title": "Engineer"}, {"id": 2, "title": "Designer"}]}
        )

    with api(settings, handler) as client:
        result = client.post("/v1/records", json=evidence).raise_for_status().json()
        source = result["sources"][0]
        assert result["status"] == "failed" and not source["records"]
        assert "matched_records" not in source and source["incomplete"]
        assert source["unsearched"] == 2
        assert (
            source["limitations"]
            == "No listing exposes a description. The phrase could not be checked."
        )


def test_search_description_quotes_the_first_match_verbatim() -> None:
    text = (
        "Our revenue systems grew through years of acquisitions and quick fixes. "
        "Lead our  HubSpot\tto\nSalesforce programme through mid-2027, then hand over "
        "to the platform group that owns the nightly synchronisation jobs."
    )
    found = search_description(text, "hubspot to salesforce")
    assert found.searchable and found.excerpt is not None
    assert found.excerpt.startswith("…") and found.excerpt.endswith("…")
    assert "HubSpot\tto\nSalesforce programme" in found.excerpt
    assert "mid-2027" in found.excerpt
    assert len(found.excerpt) < 260
    assert search_description("Nothing relevant here.", "hubspot") == (None, True)
    assert search_description(None, "hubspot") == (None, False)
    assert search_description("   ", "hubspot") == (None, False)
    folded = "ß Straße and İstanbuL details around the phrase target"
    assert search_description(folded, "STRASSE AND")[0] is not None


def test_the_directory_documents_the_description_input() -> None:
    entry = next(item for item in list_workflows() if item.id == "hiring")
    schema = entry.input_schema["properties"]
    assert "description" in schema and "title" in schema
    assert "description" in entry.scope
