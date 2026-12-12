"""Exercise MCP resource lifetime and exact field lineage across held pages."""

import csv
import json
from io import StringIO

import httpx
import pytest
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session as connect
from pydantic import AnyUrl

from pergamon.brief import Brief, brief
from pergamon.cache import MemoryCache
from pergamon.catalog import Catalog
from pergamon.cli import main
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.mcp_server import build_mcp_server, create_server
from pergamon.providers.factory import build_adapters
from pergamon.questions import Report
from pergamon.registry import ProviderRegistry

Q = "What charity has EIN 13-1684331?"


@pytest.fixture
def backend(settings):
    calls = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        assert request.url.path.endswith("131684331.json")
        org = dict(ein=131684331, name="Ford Foundation", city="New York", state="NY")
        return httpx.Response(200, json={"organization": org})

    settings.enable_ask = True
    http = HttpGateway(settings, transport=httpx.MockTransport(upstream), resolve_dns=False)
    cache = MemoryCache()
    registry = ProviderRegistry(build_adapters(settings, http))
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=cache)
    return build_mcp_server(
        settings=settings,
        http=http,
        gateway=gateway,
        registry=registry,
        cache=cache,
        catalog=Catalog.load(),
        compact=True,
    ), calls


async def read(client, uri):
    (entry,) = (await client.read_resource(AnyUrl(uri))).contents
    return entry.text


async def test_session_scoped_resources_without_refetch(backend):
    server, calls = backend
    async with connect(server) as client, connect(server) as other:
        params = {"question": Q, "view": "brief", "fresh": True}
        page = (await client.call_tool("ask", params)).structuredContent
        assert page["kind"] == "brief" and page["row_count"] == 1
        assert "records" not in page["sources"][0] and "snapshot" not in page
        assert Brief.model_validate(page).resources.next is None
        refs = page["resources"]
        with pytest.raises(McpError, match="unavailable"):
            await read(other, refs["report"])
        preview = await client.call_tool("ask", dict(params, preview=True))
        assert preview.structuredContent["status"] == "preview"
        data = json.loads(await read(client, refs["report"]))
        assert page["rows"] == data["rows"]
        assert page["sources"][0]["provenance"] == data["sources"][0]["provenance"]
        assert (
            json.loads(await read(client, refs["report"].replace("report.json", "pages/1"))) == page
        )
        assert list(csv.DictReader(StringIO(await read(client, refs["csv"]))))[0]["title"] == (
            "Ford Foundation"
        )
        recipe = json.loads(await read(client, refs["recipe"]))
        assert recipe["request"]["previous"] == data["snapshot"]
        assert len(calls) == 1
        full = (await client.call_tool("ask", recipe["request"])).structuredContent
        assert full["changes"]["unchanged"] == 1 and full["sources"][0]["records"]
        assert data == json.loads(await read(client, refs["report"]))
        second = (await client.call_tool("ask", params)).structuredContent
        assert second["resources"]["report"] != refs["report"]
        with pytest.raises(McpError, match="unavailable"):
            await read(client, refs["report"])
        assert len(calls) == 3


async def test_no_templates_on_default_server(settings):
    settings.enable_ask = False
    async with connect(create_server(settings, compact=True)) as client:
        templates = (await client.list_resource_templates()).resourceTemplates
        assert all("pergamon://reports/" not in x.uriTemplate for x in templates)


async def test_saved_pages_reindex_and_keep_disagreements_and_errors(backend, tmp_path, capsys):
    server, calls = backend
    async with connect(server) as client:
        data = (await client.call_tool("ask", {"question": Q})).structuredContent
    failure = dict(
        call=data["sources"][0]["call"],
        status="error",
        error={"code": "timeout", "message": "Read timed out", "retryable": True},
    )
    data["sources"].insert(0, failure)
    data["status"] = "partial"
    first = data["rows"][0]
    for value in first["fields"].values():
        value["source"] = 1
    data["rows"] = [dict(first, key=str(i)) for i in range(6)]
    last = data["rows"][-1]
    last["conflicts"] = {"title": [first["fields"]["id"]]}
    last["gaps"] = {"industry": "unresolved"}
    del data["snapshot"]
    report = Report.model_validate(data)
    page = brief(report, token="local")
    assert page.pages == 2 and page.resources.next == "pergamon://reports/local/pages/2"
    assert page.source_calls == 2 and page.failures[0].error.retryable
    assert page.rows[0].key == "5" and page.rows_with_conflicts == 1
    assert page.rows[0].gaps == last["gaps"]
    assert page.rows[0].conflicts["title"][0].source == 0
    assert report.rows[-1].fields["title"].source == 1
    path = tmp_path / "report.json"
    path.write_text(report.model_dump_json())
    args = ["export", str(path), "--format", "brief", "--page"]
    assert main([*args, "2"]) == 3
    saved = json.loads(capsys.readouterr().out)
    assert saved["rows"][0]["key"] == "4" and "resources" not in saved
    for number in ["0", "3"]:
        assert main([*args, number]) == 2
        empty = capsys.readouterr()
        assert not empty.out and json.loads(empty.err)["code"] == "invalid_page"
    assert len(calls) == 1
