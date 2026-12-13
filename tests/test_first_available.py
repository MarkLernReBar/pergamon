"""Source substitution retains the failed evidence and the requested identity."""

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.mcp_server import create_server


@pytest.mark.parametrize("miss", ["wrong-doi", "unavailable", "match"])
def test_ordered_alternatives_stop_at_requested_doi(settings, miss):
    seen = []
    doi = "10.1000/wanted"

    def upstream(request):
        seen.append(request.url.host)
        if request.url.host == "api.crossref.org":
            if miss == "unavailable":
                return httpx.Response(404)
            found = "10.1000/different" if miss == "wrong-doi" else doi
            return httpx.Response(200, json={"message": {"DOI": found, "title": ["Paper"]}})
        assert request.url.host == "www.ebi.ac.uk"
        return httpx.Response(
            200,
            json={
                "hitCount": 1,
                "resultList": {
                    "result": [{"doi": doi, "title": "Paper", "source": "MED", "id": "12345"}]
                },
            },
        )

    task = {
        "topic": "papers",
        "query": doi,
        "first_available": True,
        "providers": ["crossref", "europepmc", "pubmed"],
    }
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(upstream), resolve_dns=False)
    ) as api:
        preview = api.post("/v1/research", json={**task, "preview": True}).json()
        assert not seen and [r["call"]["provider"] for r in preview["sources"]] == task["providers"]
        report = api.post("/v1/research", json=task).raise_for_status().json()
        assert seen == ["api.crossref.org"] + ([] if miss == "match" else ["www.ebi.ac.uk"])
        assert report["status"] == ("partial" if miss == "unavailable" else "complete")
        assert report["record_count"] == 1
        answer = report["sources"][-1]
        assert answer["records"][0]["identifiers"]["doi"] == doi
        assert seen[-1] in answer["provenance"]["source_urls"][0]
        if miss == "wrong-doi":
            assert report["sources"][0]["excluded"] == 1
        if miss == "unavailable":
            assert report["sources"][0]["error"]


def test_record_batch_is_parallel_by_default_and_explicitly_ordered_on_request(settings):
    def upstream(request):
        doi = request.url.path.removeprefix("/works/")
        return httpx.Response(200, json={"message": {"DOI": doi, "title": ["Paper"]}})

    calls = [
        {"provider": "crossref", "capability": "works.get", "options": {"doi": "10.1000/" + name}}
        for name in ["one", "two"]
    ]
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(upstream), resolve_dns=False)
    ) as api:
        for flags, size in [({}, 2), ({"first_available": True}, 1)]:
            result = api.post("/v1/records", json={"calls": calls, **flags}).json()
            assert result["record_count"] == size and len(result["sources"]) == size


async def test_compact_mcp_exposes_the_same_optional_strategy(settings):
    tools = await create_server(settings, compact=True).list_tools()
    for key in ("research", "read_records"):
        schema = next(tool.inputSchema for tool in tools if tool.name == key)
        assert schema["properties"]["first_available"]["default"] is False


def test_cli_previews_the_fallbacks(capsys):
    assert (
        main(["research", "papers", "10.1038/nature12373", "--first-available", "--preview"]) == 0
    )
    output = capsys.readouterr().out
    assert "crossref" in output and "europepmc" in output
