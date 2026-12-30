from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.commerce_sources import (
    CostOfLivingOptions,
    CpscAdapter,
    OpenBeautyFactsAdapter,
    OpenPricesAdapter,
    UkLandRegistryAdapter,
    _jsonstat_records,
    build_adapters,
)
from pergamon.providers.markets_sources import EurostatAdapter

PRICE_ITEM = {
    "id": 42,
    "price": 2.5,
    "currency": "EUR",
    "type": "PRODUCT",
    "created": "2024-03-01T10:00:00Z",
    "product": {"code": "3017620422003", "product_name": "Hazelnut spread", "brands": "Ferrero"},
    "location": {"osm_name": "Test Market", "osm_address_country_code": "FR"},
}

CPSC_RECALL = {
    "RecallID": 10310,
    "RecallNumber": "25337",
    "RecallDate": "2025-06-12T00:00:00",
    "Title": "Mattresses recalled",
    "Description": "The mattresses violate federal flammability regulations.",
    "URL": "https://www.cpsc.gov/Recalls/2025/mattress",
    "Companies": [{"Name": "Superior Importers Company"}],
    "Hazards": [{"Name": "Fire"}],
    "Products": [{"Name": "Hybrid mattress"}],
}

LANDREG_BINDING = {
    "date": {"value": "2019-10-11"},
    "price": {"value": "170000"},
    "paon": {"value": "12"},
    "street": {"value": "TOLLHOUSE HILL"},
    "town": {"value": "NOTTINGHAM"},
    "ptype": {"value": "http://landregistry.data.gov.uk/def/common/terraced"},
}

EUROSTAT_JSONSTAT = {
    "version": "2.0",
    "class": "dataset",
    "id": ["freq", "unit", "coicop", "geo", "time"],
    "size": [1, 1, 1, 2, 2],
    "value": {"0": 2.4, "1": 2.6, "2": 3.1, "3": 2.9},
    "dimension": {
        "freq": {"category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "unit": {"category": {"index": {"RCH_A": 0}, "label": {"RCH_A": "Annual rate of change"}}},
        "coicop": {"category": {"index": {"CP00": 0}, "label": {"CP00": "All-items HICP"}}},
        "geo": {
            "category": {
                "index": {"DE": 0, "FR": 1},
                "label": {"DE": "Germany", "FR": "France"},
            }
        },
        "time": {
            "category": {
                "index": {"2024-01": 0, "2024-02": 1},
                "label": {"2024-01": "2024-01", "2024-02": "2024-02"},
            }
        },
    },
}


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def test_build_adapters_covers_each_provider_once(settings) -> None:
    adapters = build_adapters(
        _gateway(settings, lambda request: httpx.Response(200, json={}))
    )
    assert [adapter.provider_id for adapter in adapters] == [
        "open-prices",
        "openbeautyfacts",
        "cpsc",
        "uk-land-registry",
    ]


async def test_open_prices_search_maps_records_and_primitives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "prices.openfoodfacts.org"
        assert request.url.params["product_code"] == "3017620422003"
        assert request.url.params["page_size"] == "5"
        return httpx.Response(
            200, json={"items": [PRICE_ITEM], "count": 1, "page": 1, "page_count": 1}
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        OpenPricesAdapter(http),
        "prices.search",
        {"product_code": "3017620422003", "page_size": 5},
    )
    await http.close()

    record = result.data["records"][0]
    assert record["price"] == 2.5
    assert record["currency"] == "EUR"
    assert record["store"] == "Test Market"
    assert result.data["count"] == len(result.primitives) == 1
    primitive = result.primitives[0]
    assert primitive.kind == "observation"
    assert primitive.metric == "retail_price"
    assert primitive.value == 2.5
    assert primitive.unit == "EUR"
    assert primitive.identifiers == {"product_code": "3017620422003"}
    assert result.page is not None and result.page.total == 1


async def test_open_prices_requires_a_bounding_filter(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={"items": []}))
    with pytest.raises(ValidationError):
        await call_adapter(OpenPricesAdapter(http), "prices.search", {})
    with pytest.raises(ValidationError):
        await call_adapter(OpenPricesAdapter(http), "prices.search", {"product_code": "abc"})
    await http.close()


async def test_open_beautyfacts_returns_product(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v2/product/8004120910562.json"
        return httpx.Response(
            200,
            json={
                "code": "8004120910562",
                "status": 1,
                "status_verbose": "product found",
                "product": {
                    "code": "8004120910562",
                    "product_name": "Aloe cream",
                    "brands": "Test Brand",
                    "quantity": "50ml",
                },
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        OpenBeautyFactsAdapter(http), "products.get", {"barcode": "8004120910562"}
    )
    await http.close()

    assert result.data["product"]["name"] == "Aloe cream"
    assert result.data["count"] == 1
    primitive = result.primitives[0]
    assert primitive.kind == "product"
    assert primitive.title == "Aloe cream"
    assert primitive.brand == "Test Brand"


async def test_open_beautyfacts_missing_product_raises(settings) -> None:
    http = _gateway(
        settings,
        lambda request: httpx.Response(
            200, json={"status": 0, "status_verbose": "product not found"}
        ),
    )
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            OpenBeautyFactsAdapter(http), "products.get", {"barcode": "3600542615958"}
        )
    await http.close()


async def test_cpsc_search_maps_recall_event(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.saferproducts.gov"
        assert request.url.params["RecallDateStart"] == "2025-06-01"
        assert request.url.params["RecallDateEnd"] == "2025-06-15"
        return httpx.Response(200, json=[CPSC_RECALL])

    http = _gateway(settings, handler)
    result = await call_adapter(
        CpscAdapter(http), "recalls.search", {"start_date": "2025-06-01", "end_date": "2025-06-15"}
    )
    await http.close()

    assert result.data["records"][0]["recall_number"] == "25337"
    assert result.data["count"] == len(result.primitives) == 1
    primitive = result.primitives[0]
    assert primitive.kind == "event"
    assert primitive.start_at is not None and primitive.start_at.year == 2025
    assert primitive.organizer == "Superior Importers Company"
    assert primitive.labels == ["Fire"]


async def test_cpsc_rejects_over_long_date_range(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    with pytest.raises(ValidationError):
        await call_adapter(
            CpscAdapter(http),
            "recalls.search",
            {"start_date": "2025-01-01", "end_date": "2025-12-31"},
        )
    with pytest.raises(ValidationError):
        await call_adapter(
            CpscAdapter(http),
            "recalls.search",
            {"start_date": "2025-06-15", "end_date": "2025-06-01"},
        )
    await http.close()


async def test_cpsc_empty_window_returns_zero(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    result = await call_adapter(
        CpscAdapter(http), "recalls.search", {"start_date": "2025-01-01", "end_date": "2025-01-07"}
    )
    await http.close()
    assert result.data == {"records": [], "count": 0}
    assert result.primitives == []


async def test_land_registry_builds_sparql_and_records(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "landregistry.data.gov.uk"
        query = request.url.params["query"]
        assert "lrcommon:postcode 'NG1 5FS'" in query
        assert "LIMIT 5" in query
        assert request.url.params["format"] == "json"
        return httpx.Response(
            200,
            json={
                "head": {"vars": ["date", "price"]},
                "results": {"bindings": [LANDREG_BINDING]},
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        UkLandRegistryAdapter(http), "house_prices.search", {"postcode": "ng1 5fs", "limit": 5}
    )
    await http.close()

    record = result.data["records"][0]
    assert record["price"] == 170000.0
    assert record["property_type"] == "terraced"
    assert record["address"] == "12, TOLLHOUSE HILL, NOTTINGHAM"
    assert result.data["count"] == len(result.primitives) == 1
    primitive = result.primitives[0]
    assert primitive.kind == "observation"
    assert primitive.metric == "price_paid"
    assert primitive.value == 170000.0
    assert primitive.unit == "GBP"


async def test_land_registry_rejects_bad_postcode(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    with pytest.raises(ValidationError):
        await call_adapter(UkLandRegistryAdapter(http), "house_prices.search", {"postcode": "1234"})
    await http.close()


def test_eurostat_jsonstat_mapping() -> None:
    mapped = _jsonstat_records(EUROSTAT_JSONSTAT, _cost_options())
    assert mapped == [
        {"geo": "DE", "geo_label": "Germany", "time": "2024-01", "coicop": "CP00",
         "coicop_label": "All-items HICP", "unit": "Annual rate of change", "value": 2.4},
        {"geo": "DE", "geo_label": "Germany", "time": "2024-02", "coicop": "CP00",
         "coicop_label": "All-items HICP", "unit": "Annual rate of change", "value": 2.6},
        {"geo": "FR", "geo_label": "France", "time": "2024-01", "coicop": "CP00",
         "coicop_label": "All-items HICP", "unit": "Annual rate of change", "value": 3.1},
        {"geo": "FR", "geo_label": "France", "time": "2024-02", "coicop": "CP00",
         "coicop_label": "All-items HICP", "unit": "Annual rate of change", "value": 2.9},
    ]


def _cost_options() -> CostOfLivingOptions:
    return CostOfLivingOptions(countries=["DE", "FR"], year=2024)


async def test_eurostat_execute_builds_url_and_primitives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "ec.europa.eu"
        assert request.url.path.endswith("/data/prc_hicp_manr")
        assert request.url.params["sinceTimePeriod"] == "2024-01"
        assert request.url.params["untilTimePeriod"] == "2024-12"
        assert request.url.params["coicop"] == "CP00"
        assert sorted(request.url.params.get_list("geo")) == ["DE", "FR"]
        return httpx.Response(200, json=EUROSTAT_JSONSTAT)

    http = _gateway(settings, handler)
    result = await call_adapter(
        EurostatAdapter(http), "cost_of_living.index", {"countries": ["FR", "DE"], "year": 2024}
    )
    await http.close()

    assert result.data["count"] == len(result.primitives) == 4
    primitive = result.primitives[0]
    assert primitive.kind == "observation"
    assert primitive.metric == "hicp_inflation_rate"
    assert primitive.unit == "percent"
    assert primitive.observed_at is not None and primitive.observed_at.year == 2024


async def test_eurostat_malformed_payload_raises(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={"unexpected": True}))
    with pytest.raises(UpstreamError):
        await call_adapter(
            EurostatAdapter(http), "cost_of_living.index", {"countries": ["DE"], "year": 2024}
        )
    await http.close()


@pytest.mark.parametrize(
    ("adapter_type", "capability", "options", "changed", "empty"),
    [
        (
            OpenPricesAdapter,
            "prices.search",
            {"country": "FR"},
            {"items": [{"amount": 2.5}]},
            {"items": [], "count": 0},
        ),
        (
            CpscAdapter,
            "recalls.search",
            {"start_date": "2024-01-01", "end_date": "2024-01-31"},
            [{"Number": 1}],
            [],
        ),
        (
            UkLandRegistryAdapter,
            "house_prices.search",
            {"postcode": "SW1A 1AA"},
            {"results": {"bindings": [{"amount": {"value": "1"}}]}},
            {"results": {"bindings": []}},
        ),
    ],
)
async def test_changed_rows_raise_and_an_empty_list_stays_empty(
    settings, adapter_type, capability, options, changed, empty
) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=changed))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(adapter_type(http), capability, options)
    await http.close()
    http = _gateway(settings, lambda request: httpx.Response(200, json=empty))
    result = await call_adapter(adapter_type(http), capability, options)
    await http.close()
    assert result.data["records"] == []


async def test_beauty_answer_without_a_product_raises(settings) -> None:
    for body in ({"status": 1}, {"status": 1, "product": {}}):
        http = _gateway(settings, lambda request, body=body: httpx.Response(200, json=body))
        with pytest.raises(UpstreamError):
            await call_adapter(
                OpenBeautyFactsAdapter(http), "products.get", {"barcode": "3560070000000"}
            )
        await http.close()
