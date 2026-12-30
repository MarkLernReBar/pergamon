from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers.opendata import (
    CKANAdapter,
    DataCiteAdapter,
    GBIFAdapter,
    OpenFoodFactsAdapter,
    OpenMeteoAdapter,
    OpenTopoDataAdapter,
    SocrataAdapter,
    ZenodoAdapter,
)


async def test_socrata_query_uses_resource_path(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.cityofchicago.org"
        assert request.url.path == "/resource/ydr8-5enu.json"
        assert request.url.params["$limit"] == "1"
        assert request.headers.get("x-app-token") == "my-socrata-token"
        return httpx.Response(200, json=[{"permit_": "1"}])

    tokenized = settings.model_copy(update={"socrata_app_token": "my-socrata-token"})
    http = HttpGateway(tokenized, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        SocrataAdapter(tokenized, http),
        "records.query",
        {"site": "chicago", "dataset_id": "ydr8-5enu", "limit": 1},
    )
    await http.close()
    assert result.data["records"] == [{"permit_": "1"}]
    assert "my-socrata-token" not in result.model_dump_json()


@pytest.mark.parametrize("reject_status", [403, 429])
async def test_socrata_query_falls_back_to_soda3_on_403_or_429(
    settings, reject_status: int
) -> None:
    requests_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, request.url.path))
        assert request.headers.get("x-app-token") == "socrata-tok"
        if request.method == "GET":
            return httpx.Response(reject_status, json={"message": "rejected"})
        assert request.method == "POST"
        assert request.url.path == "/api/v3/views/az4n-8mr2/query.json"
        payload = json.loads(request.content)
        assert payload["query"] == (
            "SELECT dot_number,legal_name WHERE phy_state = 'OH' "
            "ORDER BY dot_number LIMIT 5 OFFSET 2"
        )
        return httpx.Response(200, json=[{"dot_number": "123", "legal_name": "ACME TRUCKING"}])

    tokenized = settings.model_copy(
        update={
            "socrata_app_token": "socrata-tok",
            "socrata_sites": {
                **settings.socrata_sites,
                "transportation": "https://data.transportation.gov",
            },
        }
    )
    http = HttpGateway(tokenized, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = SocrataAdapter(tokenized, http)
    query_opts = {
        "site": "transportation",
        "dataset_id": "az4n-8mr2",
        "select": "dot_number,legal_name",
        "where": "phy_state = 'OH'",
        "order": "dot_number",
        "limit": 5,
        "offset": 2,
    }
    result = await call_adapter(adapter, "records.query", query_opts)
    first_count = len(requests_seen)
    second = await call_adapter(adapter, "records.query", query_opts)
    await http.close()
    assert requests_seen[0] == ("GET", "/resource/az4n-8mr2.json")
    assert requests_seen[first_count - 1] == ("POST", "/api/v3/views/az4n-8mr2/query.json")
    # Subsequent query on the same dataset skips SODA 2 retries and hits SODA 3 directly.
    assert requests_seen[first_count:] == [("POST", "/api/v3/views/az4n-8mr2/query.json")]
    assert result.data["records"] == [{"dot_number": "123", "legal_name": "ACME TRUCKING"}]
    assert second.data["records"] == [{"dot_number": "123", "legal_name": "ACME TRUCKING"}]
    assert result.source_urls == ["https://data.transportation.gov/api/v3/views/az4n-8mr2/query.json"]
    assert "socrata-tok" not in result.model_dump_json()


async def test_socrata_query_without_token_does_not_call_soda3_on_429(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert "x-app-token" not in request.headers
        return httpx.Response(429, json={"message": "Too many requests"})

    anon = settings.model_copy(update={"socrata_app_token": None})
    http = HttpGateway(anon, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(UpstreamRateLimited):
        await call_adapter(
            SocrataAdapter(anon, http),
            "records.query",
            {"site": "chicago", "dataset_id": "ydr8-5enu", "limit": 1},
        )
    await http.close()


async def test_ckan_package_search(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.sanjoseca.gov"
        return httpx.Response(
            200,
            json={"success": True, "result": {"count": 1, "results": [{"name": "permits"}]}},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        CKANAdapter(settings, http),
        "packages.search",
        {"site": "sanjose", "query": "permits", "rows": 1},
    )
    await http.close()
    assert result.data["packages"][0]["name"] == "permits"


async def test_openfoodfacts_product_get(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": 1, "product": {"code": "3017620422003", "product_name": "Nutella"}},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        OpenFoodFactsAdapter(http), "products.get", {"barcode": "3017620422003"}
    )
    await http.close()
    assert result.data["product"]["product_name"] == "Nutella"


async def test_gbif_species_search(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/species/search"
        return httpx.Response(
            200, json={"count": 1, "results": [{"key": 1, "scientificName": "Quercus"}]}
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        GBIFAdapter(http), "species.search", {"query": "Quercus", "limit": 1}
    )
    await http.close()
    assert result.data["results"][0]["key"] == 1


async def test_openmeteo_forecast_uses_coordinates(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["latitude"] == "39.7392"
        assert request.url.params["current"] == "temperature_2m"
        return httpx.Response(200, json={"current": {"temperature_2m": 20.0}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        OpenMeteoAdapter(http),
        "forecast.get",
        {"latitude": 39.7392, "longitude": -104.9847, "forecast_days": 1},
    )
    await http.close()
    assert result.data["forecast"]["current"]["temperature_2m"] == 20.0


async def test_opentopodata_serializes_locations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["locations"] == "39.7,-104.9|40.0,-105.0"
        return httpx.Response(200, json={"results": [{"elevation": 1600}]})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        OpenTopoDataAdapter(http),
        "elevation.get",
        {"dataset": "srtm90m", "locations": [(39.7, -104.9), (40.0, -105.0)]},
    )
    await http.close()
    assert result.data["elevation"]["results"][0]["elevation"] == 1600


async def test_datacite_search_uses_page_params(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["page[size]"] == "1"
        return httpx.Response(
            200,
            json={"data": [{"id": "10.1/test"}], "meta": {"total": 1, "totalPages": 1}},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        DataCiteAdapter(http), "dois.search", {"query": "test", "page_size": 1}
    )
    await http.close()
    assert result.data["records"][0]["id"] == "10.1/test"


async def test_zenodo_search_reads_hits(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"hits": {"total": 1, "hits": [{"id": 123, "title": "Dataset"}]}},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(ZenodoAdapter(http), "records.search", {"query": "test", "size": 1})
    await http.close()
    assert result.data["records"][0]["id"] == 123


@pytest.mark.parametrize(
    ("adapter", "capability", "options", "body"),
    [
        (
            CKANAdapter,
            "packages.get",
            {"site": "sanjose", "id": "permits"},
            {"success": True, "result": {}},
        ),
        (OpenFoodFactsAdapter, "products.get", {"barcode": "3017620422003"}, {"item": {}}),
        (GBIFAdapter, "species.get", {"key": 1}, {"message": "moved"}),
        (GBIFAdapter, "occurrences.get", {"key": 1}, {}),
        (OpenMeteoAdapter, "forecast.get", {"latitude": 1, "longitude": 1}, {"latitude": 1}),
        (OpenTopoDataAdapter, "elevation.get", {"locations": [[1, 1]]}, {"status": "OK"}),
        (DataCiteAdapter, "dois.get", {"doi": "10.5281/zenodo.1"}, {"record": {}}),
        (ZenodoAdapter, "records.get", {"id": 1}, {"title": "Moved"}),
    ],
)
async def test_a_record_of_another_shape_is_an_error(
    settings, adapter, capability, options, body
) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=body)),
        resolve_dns=False,
    )
    source = adapter(settings, http) if adapter is CKANAdapter else adapter(http)
    with pytest.raises(UpstreamError) as error:
        await call_adapter(source, capability, options)
    assert not isinstance(error.value, ResourceNotFound)
    await http.close()


async def test_a_product_the_publisher_does_not_know_is_not_found(settings) -> None:
    reply = httpx.Response(200, json={"status": 0, "status_verbose": "product not found"})
    http = HttpGateway(settings, transport=httpx.MockTransport(lambda _: reply), resolve_dns=False)
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            OpenFoodFactsAdapter(http), "products.get", {"barcode": "3017620422003"}
        )
    await http.close()
