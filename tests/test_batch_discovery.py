from __future__ import annotations

import asyncio

import httpx

from pergamon.app import create_app
from pergamon.cache import MemoryCache
from pergamon.contracts import ExecuteRequest
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.registry import ProviderRegistry


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


async def test_batch_preserves_order_and_partial_errors(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    async with _client(app) as client:
        response = await client.post(
            "/v1/batch",
            json={
                "calls": [
                    {
                        "provider": "crossref",
                        "capability": "works.search",
                        "options": {"query": "one", "limit": 1},
                    },
                    {
                        "provider": "missing",
                        "capability": "works.search",
                        "options": {},
                    },
                    {
                        "provider": "crossref",
                        "capability": "works.search",
                        "options": {"query": "two", "limit": 1},
                    },
                ]
            },
        )
    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["index"] for item in items] == [0, 1, 2]
    assert items[0]["success"] is True
    assert items[1]["success"] is False
    assert items[1]["error"]["code"] == "provider_not_found"
    assert items[2]["success"] is True


async def test_discovery_returns_providers_capabilities_and_catalog(settings) -> None:
    app = create_app(settings)
    async with _client(app) as client:
        response = await client.get("/v1/search?q=crossref")
        providers = await client.get("/v1/providers/search?q=crossref")
        capabilities = await client.get("/v1/capabilities/search?q=works.search")
    assert response.status_code == 200
    payload = response.json()
    assert any(provider["id"] == "crossref" for provider in payload["providers"])
    assert any(
        capability["provider"] == "crossref"
        and capability["capability"] == "works.search"
        for capability in payload["capabilities"]
    )
    assert {entry["slug"] for entry in payload["catalog"]} >= {"crossref", "crossref-org"}
    assert providers.json()[0]["id"] == "crossref"
    assert capabilities.json()[0]["capability"] == "works.search"


async def test_gzip_and_cache_headers(settings) -> None:
    app = create_app(settings)
    async with _client(app) as client:
        response = await client.get(
            "/v1/providers",
            headers={"Accept-Encoding": "gzip"},
        )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=300"
    assert response.headers.get("content-encoding") == "gzip"


async def test_singleflight_coalesces_concurrent_cache_misses(settings) -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return httpx.Response(200, json={"message": {"items": [], "total-results": 0}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    gateway = Gateway(
        settings=settings,
        registry=ProviderRegistry([CrossrefAdapter(http)]),
        http=http,
        cache=MemoryCache(),
    )
    request = ExecuteRequest(
        provider="crossref",
        capability="works.search",
        options={"query": "same", "limit": 1},
    )
    responses = await asyncio.gather(
        *(gateway.execute_coalesced(request, request_id=str(index)) for index in range(10))
    )
    await http.close()
    assert calls == 1
    assert all(response.data == responses[0].data for response in responses)
