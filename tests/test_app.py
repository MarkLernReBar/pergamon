from __future__ import annotations

import httpx

from pergamon.app import create_app


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    )


async def test_health_and_provider_catalog(settings) -> None:
    app = create_app(settings)
    async with _client(app) as client:
        health = await client.get("/healthz")
        providers = await client.get("/v1/providers")
        detail = await client.get("/v1/providers/crossref")
        missing = await client.get("/v1/providers/nope")

    assert health.status_code == 200
    provider_ids = {item["id"] for item in providers.json()["providers"]}
    assert health.json()["providers"] == len(provider_ids)
    assert {
        "arxiv",
        "clinicaltrials",
        "crossref",
        "europepmc",
        "federalregister",
        "gleif",
        "greenhouse",
        "hackernews",
        "npi",
        "openfda",
        "pubmed",
        "sec",
        "usaspending",
        "wikipedia",
        "worldbank",
        "workday",
    } <= provider_ids
    assert detail.status_code == 200
    assert {item["id"] for item in detail.json()["capability_schemas"]} == {
        "articles.search",
        "works.search",
        "works.get",
        "journals.get",
        "journals.works",
        "works.updates",
        "works.references",
    }
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "provider_not_found"


async def test_scrape_validates_options_and_returns_typed_error(settings) -> None:
    app = create_app(settings)
    async with _client(app) as client:
        response = await client.post(
            "/v1/scrape",
            json={
                "provider": "crossref",
                "capability": "works.search",
                "options": {"query": ""},
            },
        )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_options"
    assert response.headers["x-request-id"]


async def test_scrape_executes_real_adapter_through_http_boundary(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"message": {"total-results": 1, "items": [{"DOI": "10.1/test"}]}},
        )

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    async with _client(app) as client:
        response = await client.post(
            "/v1/scrape",
            json={
                "provider": "crossref",
                "capability": "works.search",
                "options": {"query": "test", "limit": 1},
            },
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["items"] == [{"DOI": "10.1/test"}]
    assert payload["provenance"]["attribution"] == "Crossref"
    assert payload["provenance"]["cache_hit"] is False


async def test_openapi_contains_execute_contract(settings) -> None:
    app = create_app(settings)
    async with _client(app) as client:
        response = await client.get("/openapi.json")
    assert response.status_code == 200
    assert "/v1/scrape" in response.json()["paths"]
