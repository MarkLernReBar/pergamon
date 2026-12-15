"""A brief and its evidence must agree even when an agent cannot read MCP resources."""

import csv
import io
import json
from pathlib import Path

import httpx
import pytest
from mcp.shared.memory import create_connected_server_and_client_session as connect
from pydantic import AnyUrl, ValidationError
from test_documents import _pdf_bytes
from test_erate import APPLICATIONS, ERATE, FUNDED, RFP_DOCS, api, usac_handler

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.investigations import InvestigationRecipe
from pergamon.mcp_server import build_mcp_server

BASE = Path(__file__).resolve().parents[1] / "docs/recipes"
ROUTE = "/v1/investigations/run"
BOOK = {
    "version": 1,
    "steps": {"requests": ERATE},
    "attachments": [{"step": "requests", "phrase": "deadline for"}],
}


def _server(settings, handler):
    settings.enable_ask = False
    state = create_app(
        settings, http_transport=httpx.MockTransport(handler), resolve_dns=False
    ).state
    return build_mcp_server(
        settings=settings,
        http=state.http,
        cache=state.cache,
        registry=state.registry,
        gateway=state.gateway,
        catalog=state.catalog,
        compact=True,
    )


async def _read(client, uri):
    result = await client.read_resource(AnyUrl(uri))
    return result.contents[0].text


async def test_held_workflow_pages_and_record_reads(settings):
    seen = []
    server = _server(settings, usac_handler(APPLICATIONS, FUNDED, calls=seen))
    async with connect(server) as client, connect(server) as other:
        assert len((await client.list_tools()).tools) == 5
        args = {
            "topic": "workflow",
            "query": "erate",
            "view": "brief",
            "inputs": ERATE["inputs"],
            "limit": 3,
        }
        first = (await client.call_tool("research", args)).structuredContent
        assert first["row_count"] == 10 and len(first["rows"]) == 5
        assert first["next_search"]["inputs"]["page"] == 2
        assert first["next_search"]["limit"] == 3 and "snapshot" not in first
        before = len(seen)
        refs = first["resources"]
        full = json.loads(await _read(client, refs["report"]))
        assert len(list(csv.DictReader(io.StringIO(await _read(client, refs["csv"]))))) == 10
        refresh = json.loads(await _read(client, refs["recipe"]))
        assert refresh["previous"] == full["snapshot"] and refresh["fresh"]
        second = (await client.call_tool("research", first["next_page"])).structuredContent
        assert json.loads(await _read(client, refs["next"])) == second
        assert {r["key"] for r in first["rows"] + second["rows"]} == {
            r["key"] for r in full["rows"]
        }
        for page in (first, second):
            for row in page["rows"]:
                for fact in row["fields"].values():
                    assert page["sources"][fact["source"]]["provenance"]["source_urls"]
        stale = (await other.call_tool("research", first["next_page"])).structuredContent
        assert "unavailable" in str(stale)
        assert len(seen) == before
        records = {"calls": full["calls"][:1], "limit": 3, "view": "brief"}
        page = (await client.call_tool("read_records", records)).structuredContent
        assert page["record_count"] == 3 and page["sources"][0]["records"]
        replay = json.loads(await _read(client, page["resources"]["recipe"]))
        assert replay["calls"][0]["provider"] == "socrata"
        stale = (await client.call_tool("research", first["next_page"])).structuredContent
        assert "unavailable" in str(stale)


def test_starting_plan_precedes_all_reads_and_rejects_run_flags(settings):
    def offline(request):
        pytest.fail(str(request.url))

    with api(settings, offline) as client:
        for file in BASE.glob("*.json"):
            recipe = json.loads(file.read_bytes())
            result = client.post(ROUTE + "?preview=true", json=recipe).raise_for_status().json()
            assert result["status"] == "preview" and not result["documents"]
            assert all(not step["sources"] and step["calls"] for step in result["reports"].values())
            assert InvestigationRecipe.model_validate(result["recipe"])
        invalid = {
            "workflow": "monitor",
            "inputs": {"calls": [{"provider": "socrata", "capability": "unknown", "options": {}}]},
        }
        book = {**BOOK, "steps": {"first": ERATE, "last": invalid}, "attachments": []}
        assert client.post(ROUTE, json=book).is_error
    with pytest.raises(ValidationError):
        InvestigationRecipe.model_validate(
            {**BOOK, "steps": {"requests": {**ERATE, "fresh": True}}}
        )
    with pytest.raises(ValidationError):
        InvestigationRecipe.model_validate(
            {**BOOK, "attachments": [{"step": "unknown", "phrase": "x"}]}
        )


def test_compose_cited_documents_and_keep_disagreements(settings):
    seen = []

    def response(request):
        if request.url.host == "datahub.usac.org":
            return lookup(request)
        assert request.url.host == "publicdata.usac.org"
        seen.append(request.url.path)
        date = "January 15, 2027" if len(seen) == 1 else "January 18, 2027"
        return httpx.Response(200, content=_pdf_bytes([f"Deadline for submission {date}"]))

    docs = [dict(item) for item in RFP_DOCS[:2]]
    for i, doc in enumerate(docs):
        number, ben = doc["application_number"], doc["billed_entity_number"]
        url = f"https://publicdata.usac.org/EPC/Prd/Form470/{number}/{ben}/{i}.pdf"
        doc["rfp_documents"] = {"url": url}
    lookup = usac_handler(APPLICATIONS, FUNDED, documents=docs)
    with api(settings, response) as client:
        report = client.post(ROUTE, json=BOOK).raise_for_status().json()
        assert report["status"] == "partial" and len(seen) == 2
        assert "conflicting proposal dates" in str(report["gaps"])
        assert {d["proposal_dates"][0] for d in report["documents"]} == {"2027-01-15", "2027-01-18"}
        for finding in report["documents"]:
            assert finding["document"]["matches"][0]["page"] == 1
            assert finding["row"] in report["reports"]["requests"]["snapshot"]["entries"]
        direct = client.post("/v1/documents/read", json={"url": docs[0]["rfp_documents"]["url"]})
        assert direct.json()["matches"][0]["page"] == 1


def test_offline_cli_and_watch_validation(tmp_path, capsys):
    assert main(["investigate", str(BASE / "company-identity.json"), "--preview"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "preview"
    path = tmp_path / "recipe.json"
    path.write_text(json.dumps(ERATE))
    state = tmp_path / "watch.json"
    assert main(["watch", str(path), "--state", str(state), "--interval", "0"]) == 2
    assert "positive" in capsys.readouterr().err and not state.exists()
