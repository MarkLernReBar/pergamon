from __future__ import annotations

import httpx

from pergamon.cache import MemoryCache
from pergamon.contracts import ExecuteRequest
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.registry import ProviderRegistry


async def test_gateway_caches_normalized_response(settings) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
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
        options={"query": "test", "limit": 1},
    )
    first = await gateway.execute(request, request_id="one")
    second = await gateway.execute(request, request_id="two")
    await http.close()

    assert calls == 1
    assert first.provenance.cache_hit is False
    assert second.provenance.cache_hit is True
    assert second.data == first.data
