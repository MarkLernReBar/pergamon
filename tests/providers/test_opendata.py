from __future__ import annotations

import httpx
from conftest import call_adapter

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
        return httpx.Response(200, json=[{"permit_": "1"}])

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        SocrataAdapter(settings, http),
        "records.query",
        {"site": "chicago", "dataset_id": "ydr8-5enu", "limit": 1},
    )
    await http.close()
    assert result.data["records"] == [{"permit_": "1"}]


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
