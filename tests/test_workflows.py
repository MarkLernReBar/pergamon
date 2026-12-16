"""Exercise named recipes through the public interfaces, including their failure paths."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.config import Settings
from pergamon.mcp_server import build_mcp_server
from pergamon.workflow_models import WorkflowReport, parse_workflow_request
from pergamon.workflows import list_workflows

RUN = "/v1/workflows/run"
EXPORT = "/v1/workflows/export"
PAPER = {"workflow": "paper", "inputs": {"doi": "10.1000/test"}}
HIRING = {"workflow": "hiring", "inputs": {"provider": "greenhouse", "board": "sample"}}
SPENDING = {
    "workflow": "spending",
    "inputs": {"recipient": "Example", "start_date": "2023-01-01", "end_date": "2023-12-31"},
}


def api(settings: Settings, handler: Callable[[httpx.Request], httpx.Response]) -> TestClient:
    return TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    )


def offline(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"Unexpected publisher request to {request.url.host}")


def test_downloadable_watchlists_preview_the_published_calls_offline(settings):
    gallery = Path(__file__).resolve().parents[1] / "docs/assets/recipes.json"
    with api(settings, offline) as client:
        for entry in json.loads(gallery.read_bytes()):
            recipe = entry["recipe"]
            preview = client.post(RUN, json={**recipe, "preview": True}).raise_for_status()
            report = WorkflowReport.model_validate_json(preview.content)
            assert report.status == "preview" and not report.sources
            assert report.recipe.query_hash() == parse_workflow_request(recipe).query_hash()
            if recipe["workflow"] == "monitor":
                assert [c.model_dump(exclude_defaults=True) for c in report.calls] == recipe[
                    "inputs"
                ]["calls"]


def test_directory_preview_and_validation_are_offline(settings, tmp_path):
    settings.enable_ask = False
    settings.contact_email = None
    settings.filings_dir = tmp_path
    with api(settings, offline) as client:
        listing = client.get("/v1/workflows").raise_for_status().json()
        assert {i["id"] for i in listing} == {
            "company",
            "market",
            "hiring",
            "spending",
            "financials",
            "paper",
            "licenses",
            "monitor",
            "erate",
            "prospect",
            "growth-signals",
            "counterparty-risk",
            "property-risk",
        }
        for item in listing:
            example = item["example"]
            assert item["id"] == example["workflow"]
            assert item["input_schema"]["properties"] and item["limitations"]
            result = client.post(RUN, json={**example, "preview": True})
            if item["id"] == "financials" and result.status_code == 503:
                assert result.json()["error"]["code"] == "provider_not_configured"
                continue
            report = WorkflowReport.model_validate(result.raise_for_status().json())
            assert report.status == "preview" and report.calls
            assert not report.sources and not report.rows and not report.snapshot
            assert report.coverage.possible_providers == sorted(
                {c.provider for c in [*report.calls, *report.alternatives]}
            )
            assert result.headers["Cache-Control"] == "no-store"
        assert client.post(RUN, json={**PAPER, "inputs": {"doi": "a title"}}).status_code == 422
        assert client.post(RUN, json={"workflow": "unknown", "inputs": {}}).status_code == 422
        company = {
            "workflow": "company",
            "inputs": {"lei": "6354003LMZZAKOPXLX69", "legal_name": "X"},
        }
        assert client.post(RUN, json=company).status_code == 422
        bad = {
            "workflow": "monitor",
            "inputs": {
                "calls": [
                    {
                        "provider": "crossref",
                        "capability": "works.get",
                        "options": {"doi": "10.1000/test"},
                    },
                    {
                        "provider": "greenhouse",
                        "capability": "jobs.list",
                        "options": {"wrong_key": "typo"},
                    },
                ]
            },
        }
        assert client.post(RUN, json=bad).status_code == 422


def test_hiring_changes_require_complete_board_and_reuse_exact_evidence(settings, tmp_path, capsys):
    responses = iter(
        [
            [(1, "Engineer"), (2, "Engineer II"), (5, "Lawyer")],
            [(1, "Principal engineer"), (3, "Engineer III")],
            [(4, "Engineer IV"), (6, "Engineer VI"), (7, "Engineer VII")],
        ]
    )
    requests = []

    def handler(request):
        requests.append(request.url.path)
        return httpx.Response(
            200, json={"jobs": [{"id": i, "title": t} for i, t in next(responses)]}
        )

    job = {"workflow": "hiring", "inputs": {**HIRING["inputs"], "title": "Engineer"}, "limit": 2}
    with api(settings, handler) as client:
        first = client.post(RUN, json=job).raise_for_status().json()
        assert first["coverage"]["exhaustive"] and first["coverage"]["total"] == 2
        assert len(first["rows"]) == 2 and len(requests) == 1
        assert (
            client.post(RUN, json={**job, "limit": 1, "previous": first["snapshot"]}).status_code
            == 422
        )
        export = client.post(EXPORT, json=first)
        assert export.status_code == 200 and export.headers["Cache-Control"] == "no-store"
        assert export.headers["X-Pergamon-Status"] == "complete"
        rows = list(csv.DictReader(io.StringIO(export.text)))
        assert len(rows) == 2
        citation = json.loads(rows[0]["field_sources"])["title"]
        assert citation["provider"] == "greenhouse" and citation["path"] == "title"
        assert citation["source_urls"] == first["sources"][0]["provenance"]["source_urls"]
        path = tmp_path / "jobs.json"
        path.write_text(json.dumps(first))
        assert main(["workflow", "--export", str(path)]) == 0
        assert capsys.readouterr().out.splitlines() == export.text.splitlines()
        assert len(requests) == 1
        second = (
            client.post(RUN, json={**job, "previous": first["snapshot"]}).raise_for_status().json()
        )
        assert second["changes"] == {
            "added": ["greenhouse:3"],
            "changed": ["greenhouse:1"],
            "removed": ["greenhouse:2"],
            "unobserved": [],
            "unchanged": 0,
        }
        third = (
            client.post(RUN, json={**job, "previous": second["snapshot"]}).raise_for_status().json()
        )
        assert third["changes"]["unobserved"] == ["greenhouse:1", "greenhouse:3"]
        assert not third["changes"]["removed"] and not third["coverage"]["exhaustive"]
        assert len(requests) == 3 and all(p.endswith("/sample/jobs") for p in requests)
        first["rows"][0]["fields"]["title"]["value"] = "invented"
        assert client.post(EXPORT, json=first).status_code == 422
        assert len(requests) == 3


@pytest.mark.parametrize("mismatch", [True, False])
def test_spending_join_checks_generated_award_id_and_keeps_both_amounts(settings, mismatch):
    def handler(request):
        if request.method == "POST":
            assert json.loads(request.content)["filters"]["recipient_search_text"] == ["Example"]
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "Award ID": "A1",
                            "Recipient Name": "Example",
                            "Award Amount": 300,
                            "generated_internal_id": "CONT_AWD_A1_X",
                        },
                        {"Award ID": "A2", "Recipient Name": "Example", "Award Amount": 140},
                    ],
                    "page_metadata": {"total": 2, "hasNext": False},
                },
            )
        assert request.url.path.endswith("/CONT_AWD_A1_X/")
        return httpx.Response(
            200,
            json={
                "piid": "A1",
                "recipient": {"recipient_name": "Example", "recipient_uei": "QQQQ11112222"},
                "total_obligation": 500,
                "generated_unique_award_id": "CONT_AWD_A1_Y" if mismatch else "CONT_AWD_A1_X",
            },
        )

    with api(settings, handler) as client:
        r = client.post(RUN, json=SPENDING).raise_for_status().json()
        assert r["status"] == "partial" and len(r["sources"]) == 2
        first, second = r["rows"]
        assert "award" in second["gaps"]
        assert r["coverage"]["investigations"]["award_details"]["verified"] == int(not mismatch)
        if mismatch:
            assert "award" in first["gaps"] and "award.amount" not in first["fields"]
        else:
            assert first["links"]["award"]["status"] == "match"
            assert [cell["value"] for cell in first["conflicts"]["amount"]] == [300, 500]
            assert first["fields"]["award.amount"]["source"] == 1


def test_paper_rejects_unrelated_hits_and_retains_exact_index_when_another_fails(settings):
    def handler(request):
        if request.url.host != "www.ebi.ac.uk":
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "hitCount": 2,
                "resultList": {
                    "result": [
                        {
                            "id": "123",
                            "source": "MED",
                            "title": "Wrong record",
                            "doi": "10.1000/wrong",
                        },
                        {
                            "id": "456",
                            "source": "MED",
                            "title": "Exact record",
                            "doi": "10.1000/TEST",
                        },
                    ]
                },
            },
        )

    with api(settings, handler) as client:
        result = client.post(RUN, json=PAPER).raise_for_status().json()
        assert result["status"] == "partial"
        assert result["sources"][1]["excluded"] == 1
        assert result["sources"][0]["status"] == result["sources"][2]["status"] == "error"
        assert result["rows"][0]["fields"]["title"]["value"] == "Exact record"
        assert result["rows"][0]["fields"]["title"]["source"] == 1
        assert result["rows"][0]["gaps"]["corroboration"]
        assert "Wrong record" not in client.post(EXPORT, json=result).text


@pytest.mark.parametrize("doi", ["10.1000/test", "10.1000/other"])
def test_paper_substitutes_an_index_only_when_its_doi_matches(settings, doi):
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.url.host == "www.ebi.ac.uk":
            record = {"id": "123", "source": "MED", "title": "Paper", "doi": "10.1000/test"}
            return httpx.Response(200, json={"hitCount": 1, "resultList": {"result": [record]}})
        if request.url.host == "api.openalex.org":
            assert request.url.path == "/works/doi:10.1000/test"
            return httpx.Response(
                200,
                json={
                    "id": "https://openalex.org/W23456789",
                    "display_name": "Paper",
                    "doi": f"https://doi.org/{doi}",
                },
            )
        return httpx.Response(503)

    with api(settings, handler) as client:
        result = client.post(RUN, json=PAPER).raise_for_status().json()
        assert result["status"] == "partial"  # Crossref references and updates failed.
        assert "api.openalex.org" in hosts
        row = result["rows"][0]
        if doi == "10.1000/test":
            assert "api.datacite.org" not in hosts
            assert row["links"]["openalex"]["status"] == "match"
            citation = row["fields"]["openalex.title"]
            assert result["sources"][citation["source"]]["call"]["provider"] == "openalex"
            assert "corroboration" not in row["gaps"]
        else:
            assert "api.datacite.org" in hosts
            assert not row["links"] and "corroboration" in row["gaps"]


def test_watchlist_preserves_per_call_rows_and_unobserved_results(settings):
    calls = [
        {"provider": "greenhouse", "capability": "jobs.list", "options": {"board_token": n}}
        for n in ["one", "two"]
    ]
    errors = set()

    def handler(request):
        board = request.url.path.split("/")[-2]
        if board in errors:
            return httpx.Response(503)
        return httpx.Response(200, json={"jobs": [{"id": 42, "title": "Editor in " + board}]})

    job = {"workflow": "monitor", "inputs": {"calls": calls}}
    with api(settings, handler) as client:
        first = client.post(RUN, json=job).raise_for_status().json()
        assert len(first["snapshot"]["entries"]) == 2
        errors.add("one")
        following = {**job, "previous": first["snapshot"]}
        result = client.post(RUN, json=following).raise_for_status().json()
        assert result["status"] == "partial" and result["changes"]["unchanged"] == 1
        assert result["changes"]["unobserved"] == ["1:greenhouse:42"]
        assert not result["changes"]["removed"]
        errors.add("two")
        failed = client.post(RUN, json=following).raise_for_status().json()
        assert failed["status"] == "failed" and "snapshot" not in failed
        assert not failed["changes"]["removed"]


async def test_compact_mcp_runs_and_lists_workflows_without_extra_tools(settings):
    def handler(request):
        return httpx.Response(200, json={"jobs": [{"id": 43, "title": "Cartographer"}]})

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    state = app.state
    server = build_mcp_server(
        settings=settings,
        http=state.http,
        cache=state.cache,
        registry=state.registry,
        gateway=state.gateway,
        catalog=state.catalog,
        compact=True,
    )
    try:
        assert len(await server.list_tools()) == 5
        listing = list(await server.read_resource("pergamon://workflows"))
        assert len(json.loads(listing[0].content)) == len(list_workflows())
        schema = list(await server.read_resource("pergamon://workflows/hiring"))
        assert json.loads(schema[0].content)["id"] == "hiring"
        plan = await server.call_tool(
            "plan", {"task": "workflow hiring", "inputs": HIRING["inputs"]}
        )
        action = plan[1]["workflow"]["research"]
        preview = await server.call_tool("research", action)
        assert preview[1]["status"] == "preview" and not preview[1]["sources"]
        args = {**action, "preview": False}
        result = await server.call_tool("research", args)
        assert isinstance(result, tuple)
        report = WorkflowReport.model_validate(result[1])
        assert report.rows[0].fields["title"].value == "Cartographer"
        assert report.recipe.limit == parse_workflow_request(HIRING).limit
        for bad in ({**args, "providers": ["greenhouse"]}, {**args, "topic": "jobs"}):
            reply = await server.call_tool("research", bad)
            assert reply[1]["error"]["code"] == "invalid_options"
    finally:
        await state.http.close()
        await state.cache.close()


def test_cli_lists_and_previews_typed_requests(capsys):
    assert main(["workflows", "hiring"]) == 0
    item = json.loads(capsys.readouterr().out)
    assert item["id"] == "hiring"
    assert main(["workflow", "hiring", "--inputs", json.dumps(HIRING["inputs"]), "--preview"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert (
        result["status"] == "preview" and result["calls"][0]["options"]["board_token"] == "sample"
    )
    assert main(["workflow", "hiring", "--inputs", '{"board":"sample"}']) == 2
    assert json.loads(capsys.readouterr().err)["code"] == "invalid_request"
