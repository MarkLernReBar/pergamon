from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from pergamon.config import Settings


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        env="development",
        min_host_interval_seconds=0,
        request_timeout_seconds=2,
        default_cache_ttl_seconds=60,
    )


@pytest.fixture
def json_transport() -> Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport]:
    def build(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
        return httpx.MockTransport(handler)

    return build


async def call_adapter(
    adapter,
    capability_id: str,
    options: dict[str, object],
    *,
    request_id: str = "test",
):
    model = adapter.capability(capability_id).input_model.model_validate(options)
    return await adapter.execute(capability_id, model, request_id=request_id)
