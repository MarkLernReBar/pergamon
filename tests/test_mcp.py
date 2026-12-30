from __future__ import annotations

import httpx

from pergamon.cache import MemoryCache
from pergamon.catalog import Catalog
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.mcp_server import build_mcp_server
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.registry import ProviderRegistry


async def test_mcp_lists_tools_and_executes_provider(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    cache = MemoryCache()
    registry = ProviderRegistry([CrossrefAdapter(http)])
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=cache)
    server = build_mcp_server(
        settings=settings,
        http=http,
        cache=cache,
        registry=registry,
        gateway=gateway,
        catalog=Catalog.load(),
    )

    tools = await server.list_tools()
    assert {tool.name for tool in tools} == {
        "list_providers",
        "get_provider",
        "get_primitive_schema",
        "search_catalog",
        "get_catalog_entry",
        "search_providers",
        "search_capabilities",
        "discover",
        "execute_batch",
        "research",
        "plan",
        "read_records",
        "execute",
        "probe_account",
        "ask",
    }

    result = await server.call_tool(
        "execute",
        {
            "provider": "crossref",
            "capability": "works.search",
            "options": {"query": "test", "limit": 1},
        },
    )
    assert isinstance(result, tuple)
    structured = result[1]
    assert structured["success"] is True
    assert structured["data"]["count"] == 0
    await http.close()
    await cache.close()


async def test_mcp_returns_structured_error_for_invalid_provider(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_dns=False,
    )
    cache = MemoryCache()
    registry = ProviderRegistry([CrossrefAdapter(http)])
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=cache)
    server = build_mcp_server(
        settings=settings,
        http=http,
        cache=cache,
        registry=registry,
        gateway=gateway,
        catalog=Catalog.load(),
    )
    result = await server.call_tool(
        "execute",
        {"provider": "Invalid Provider", "capability": "works.search", "options": {}},
    )
    assert isinstance(result, tuple)
    assert result[1]["success"] is False
    assert result[1]["error"]["code"] == "invalid_request"
    await http.close()
    await cache.close()


async def test_mcp_discovery_and_batch_tools(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    cache = MemoryCache()
    registry = ProviderRegistry([CrossrefAdapter(http)])
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=cache)
    server = build_mcp_server(
        settings=settings,
        http=http,
        cache=cache,
        registry=registry,
        gateway=gateway,
        catalog=Catalog.load(),
    )

    discovery = await server.call_tool("discover", {"query": "crossref", "limit": 3})
    assert isinstance(discovery, tuple)
    assert any(
        provider["id"] == "crossref" for provider in discovery[1]["providers"]
    )

    batch = await server.call_tool(
        "execute_batch",
        {
            "calls": [
                {
                    "provider": "crossref",
                    "capability": "works.search",
                    "options": {"query": "test", "limit": 1},
                },
                {"provider": "missing", "capability": "x", "options": {}},
            ]
        },
    )
    assert isinstance(batch, tuple)
    assert batch[1]["items"][0]["success"] is True
    assert batch[1]["items"][1]["error"]["code"] == "provider_not_found"
    await http.close()
    await cache.close()
