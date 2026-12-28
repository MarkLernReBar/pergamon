"""One call through the real gateway and every provider, as a caller with a saved call makes it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest, ExecuteResponse
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry


async def call(
    settings: Settings,
    handler: Callable[[httpx.Request], httpx.Response],
    operation: str,
    **options: Any,
) -> ExecuteResponse:
    provider, _, capability = operation.partition(":")
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    gateway = Gateway(
        settings=settings,
        registry=ProviderRegistry(build_adapters(settings, http)),
        http=http,
        cache=MemoryCache(),
    )
    request = ExecuteRequest(provider=provider, capability=capability, options=options)
    try:
        return await gateway.execute(request, request_id="old")
    finally:
        await http.close()
