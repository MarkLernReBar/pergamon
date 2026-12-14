from __future__ import annotations

import httpx
import pytest

from pergamon.errors import ProviderNotConfigured
from pergamon.http import HttpGateway
from pergamon.manifest import (
    DeclarativeAdapter,
    build_manifest_adapters,
    load_manifests,
    model_from_schema,
)


def test_manifest_pack_is_unique_and_complete() -> None:
    manifests = load_manifests()
    assert len(manifests) == 44
    assert len({manifest.id for manifest in manifests}) == len(manifests)
    for manifest in manifests:
        assert manifest.capabilities
        for capability in manifest.capabilities:
            assert capability.input.get("type", "object") == "object"


def test_model_from_schema_enforces_constraints_and_forbids_extra() -> None:
    model = model_from_schema(
        "Example",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "minLength": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5, "default": 2},
                "kind": {"type": "string", "enum": ["a", "b"]},
            },
            "required": ["query", "kind"],
        },
    )
    assert model.model_validate({"query": "x", "kind": "a"}).limit == 2
    with pytest.raises(ValueError):
        model.model_validate({"query": "", "kind": "a"})
    with pytest.raises(ValueError):
        model.model_validate({"query": "x", "kind": "c"})
    with pytest.raises(ValueError):
        model.model_validate({"query": "x", "kind": "a", "extra": 1})


async def test_declarative_adapter_maps_records_and_primitives(settings) -> None:
    manifest = next(item for item in load_manifests() if item.id == "openbrewerydb")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/breweries/search"
        assert request.url.params["query"] == "ale"
        return httpx.Response(
            200,
            json=[
                {
                    "id": "brewery-1",
                    "name": "Example Brewery",
                    "brewery_type": "micro",
                    "city": "Denver",
                    "website_url": "https://example.org",
                }
            ],
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = DeclarativeAdapter(manifest, http)
    capability = adapter.capability("breweries.search")
    options = capability.input_model.model_validate({"query": "ale", "limit": 1})
    result = await adapter.execute("breweries.search", options, request_id="test")
    await http.close()

    assert result.data["count"] == 1
    assert result.primitives[0].kind == "organization"
    assert result.primitives[0].title == "Example Brewery"
    assert result.primitives[0].website == "https://example.org"


async def test_declarative_adapter_requires_auth_env(settings, monkeypatch) -> None:
    manifest = next(item for item in load_manifests() if item.id == "openstates")
    monkeypatch.delenv("PERGAMON_OPENSTATES_API_KEY", raising=False)
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        resolve_dns=False,
    )
    adapter = DeclarativeAdapter(manifest, http)
    capability = adapter.capability("bills.search")
    options = capability.input_model.model_validate({"jurisdiction": "ca", "query": "housing"})
    with pytest.raises(ProviderNotConfigured):
        await adapter.execute("bills.search", options, request_id="test")
    await http.close()


async def test_manifest_auth_header_is_applied(settings, monkeypatch) -> None:
    manifest = next(item for item in load_manifests() if item.id == "github")
    monkeypatch.setenv("PERGAMON_GITHUB_TOKEN", "secret")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret"
        return httpx.Response(200, json={"id": 1, "name": "repo", "full_name": "o/repo"})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = DeclarativeAdapter(manifest, http)
    capability = adapter.capability("repos.get")
    options = capability.input_model.model_validate({"owner": "o", "repo": "repo"})
    result = await adapter.execute("repos.get", options, request_id="test")
    await http.close()
    assert result.primitives[0].kind == "entity"
    assert result.primitives[0].title == "o/repo"


async def test_manifest_adapter_factory_returns_all_manifests(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_dns=False,
    )
    adapters = build_manifest_adapters(http)
    await http.close()
    assert len(adapters) == 44
    assert len({adapter.provider_id for adapter in adapters}) == 44


async def test_manifest_cache_ttl_and_timeout_are_applied(settings) -> None:
    manifest = next(item for item in load_manifests() if item.id == "gutendex")
    assert manifest.cache_ttl_seconds == 86400
    assert manifest.timeout_seconds == 60

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 60
        return httpx.Response(200, json={"results": []})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = DeclarativeAdapter(manifest, http)
    capability = adapter.capability("books.search")
    options = capability.input_model.model_validate({"query": "test"})
    result = await adapter.execute("books.search", options, request_id="test")
    await http.close()
    assert result.cache_ttl_seconds == 86400
