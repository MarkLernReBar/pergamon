from __future__ import annotations

import time

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.fleet_sales import (
    DATASET_ID,
    FleetSalesAdapter,
    FleetSalesOptions,
    build_adapters,
)

# Rows captured from the live dataset on 2026-12-13.
F150_ROWS = [
    {
        "equip_id": "32289",
        "vin": "1FTFX1EF1DKE12345",
        "year": "2013",
        "make": "FORD",
        "model": "F150",
        "description": "PICKUP 4WD EXTENDED CAB",
        "equipment_type": "TRUCK - LIGHT",
        "fuel_type": "UNL",
        "dept": "SPU",
        "sale_price": "11450",
        "sale_date": "2026-09-10T00:00:01.000",
        "sold_by": "MURPHYS AUCTION",
    },
    {
        "equip_id": "32291",
        "year": "2013",
        "make": "FORD",
        "model": "F150",
        "description": "PICKUP 4WD EXTENDED CAB",
        "equipment_type": "TRUCK - LIGHT",
        "fuel_type": "UNL",
        "dept": "SPU",
        "sale_price": "10500",
        "sale_date": "2026-09-10T00:00:01.000",
        "sold_by": "MURPHYS AUCTION",
    },
    {
        "equip_id": "33285",
        "year": "2015",
        "make": "FORD",
        "model": "F150",
        "description": "PICKUP 2WD EXTENDED CAB",
        "equipment_type": "TRUCK - LIGHT",
        "fuel_type": "UNL",
        "dept": "SPU",
        "sale_price": "7200",
        "sale_date": "2026-09-10T00:00:01.000",
        "sold_by": "MURPHYS AUCTION",
    },
]
NOISY_ROW = {
    "equip_id": "33913",
    "year": "2017",
    "make": "FORD",
    "model": "PIU",
    "description": "SUV PATROL",
    "equipment_type": "SUV - PATROL",
    "sale_price": "3507.9900000000002",
    "sale_date": "2025-06-20T00:00:01.000",
    "sold_by": "BIDADOO ONLINE AUCTION",
}
METADATA = {"id": DATASET_ID, "licenseId": "PUBLIC_DOMAIN", "rowsUpdatedAt": 1792527878}


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def _adapter(http: HttpGateway) -> FleetSalesAdapter:
    return FleetSalesAdapter(http, min_interval_seconds=0)


def _routes(rows, metadata=None, seen=None):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "cos-data.seattle.gov"
        if seen is not None:
            seen.append(request)
        if request.url.path == f"/api/views/{DATASET_ID}.json":
            return httpx.Response(200, json=METADATA if metadata is None else metadata)
        assert request.url.path == f"/resource/{DATASET_ID}.json"
        return httpx.Response(200, json=rows)

    return handler


async def _search(settings, options, rows, **kwargs):
    http = _gateway(settings, _routes(rows, **kwargs))
    try:
        return await call_adapter(_adapter(http), "equipment-sales.search", options)
    finally:
        await http.close()


async def test_exact_make_model_query_is_deterministic_and_includes_vin(settings) -> None:
    seen: list[httpx.Request] = []
    result = await _search(
        settings, {"make": "ford", "model": "F150", "limit": 2}, F150_ROWS[:2], seen=seen
    )

    data_request = next(r for r in seen if r.url.path.startswith("/resource/"))
    params = data_request.url.params
    assert params["$where"] == (
        "sale_price > 0 and equip_id is not null "
        "and upper(make) = upper('ford') and upper(model) = upper('F150')"
    )
    assert params["$order"] == "sale_date DESC, equip_id ASC, :id ASC"
    assert params["$limit"] == "3"
    assert params["$offset"] == "0"
    assert "vin" in params["$select"].split(",")
    assert result.data["records"][0]["vin"] == "1FTFX1EF1DKE12345"
    assert result.data["count"] == len(result.primitives) == 2
    assert result.data["has_more"] is False
    assert result.page is not None and result.page.next_cursor is None


async def test_record_carries_completed_price_stable_id_and_provenance(settings) -> None:
    result = await _search(settings, {"make": "FORD", "model": "F150"}, F150_ROWS[:1])

    record = result.data["records"][0]
    assert record == {
        "sale_id": "32289:2026-09-10",
        "equipment_id": "32289",
        "vin": "1FTFX1EF1DKE12345",
        "model_year": 2013,
        "make": "FORD",
        "model": "F150",
        "description": "PICKUP 4WD EXTENDED CAB",
        "equipment_type": "TRUCK - LIGHT",
        "system_group": None,
        "weight_category": None,
        "fuel_type": "UNL",
        "previous_department": "SPU",
        "sale_date": "2026-09-10",
        "sale_price_usd": "11450.00",
        "sale_price_cents": 1_145_000,
        "price_kind": "completed_sale_price",
        "sold_by": "MURPHYS AUCTION",
        "record_url": "https://cos-data.seattle.gov/resource/y6ef-jf2w.json?equip_id=32289",
    }
    source = result.data["source"]
    assert source["dataset_id"] == DATASET_ID
    assert source["dataset_updated_at"] == "2026-10-20"
    assert any("2019-01-12" in caveat for caveat in result.data["scope"])
    assert any("City Light" in caveat for caveat in result.data["scope"])
    assert result.license is not None and "Public Domain" in result.license
    assert result.attribution == "City of Seattle"
    assert len(result.source_urls) == 2
    assert result.source_urls[0].startswith("https://cos-data.seattle.gov/resource/y6ef-jf2w.json?")
    assert result.source_urls[1] == "https://cos-data.seattle.gov/api/views/y6ef-jf2w.json"

    primitive = result.primitives[0]
    assert primitive.id == "fleet-sales:32289:2026-09-10"
    assert primitive.kind == "observation"
    assert primitive.metric == "completed_sale_price"  # type: ignore[union-attr]
    assert primitive.value == 11450.0  # type: ignore[union-attr]
    assert primitive.unit == "USD"  # type: ignore[union-attr]
    assert primitive.identifiers == {
        "seattle_equipment_id": "32289",
        "vin": "1FTFX1EF1DKE12345",
    }
    assert primitive.observed_at is not None and primitive.observed_at.date().isoformat() == (
        "2026-09-10"
    )


async def test_float_noise_in_price_is_rounded_to_the_cent(settings) -> None:
    result = await _search(settings, {"make": "FORD", "model": "PIU"}, [NOISY_ROW])

    record = result.data["records"][0]
    assert record["sale_price_usd"] == "3507.99"
    assert record["sale_price_cents"] == 350_799
    assert record["system_group"] is None


async def test_year_and_inclusive_date_range_filter(settings) -> None:
    seen: list[httpx.Request] = []
    await _search(
        settings,
        {"year": 2013, "sold_from": "2026-09-01", "sold_to": "2026-09-30"},
        F150_ROWS[:1],
        seen=seen,
    )

    where = next(r for r in seen if r.url.path.startswith("/resource/")).url.params["$where"]
    assert "year = 2013" in where
    assert "sale_date >= '2026-09-01T00:00:00'" in where
    assert "sale_date < '2026-10-01T00:00:00'" in where


async def test_year_end_range_rolls_into_next_year(settings) -> None:
    seen: list[httpx.Request] = []
    await _search(settings, {"sold_to": "2025-12-31"}, [], seen=seen)

    where = next(r for r in seen if r.url.path.startswith("/resource/")).url.params["$where"]
    assert "sale_date < '2026-01-01T00:00:00'" in where


async def test_offset_paging_uses_lookahead_row(settings) -> None:
    seen: list[httpx.Request] = []
    result = await _search(
        settings, {"make": "FORD", "limit": 2, "offset": 4}, F150_ROWS, seen=seen
    )

    params = next(r for r in seen if r.url.path.startswith("/resource/")).url.params
    assert params["$limit"] == "3"
    assert params["$offset"] == "4"
    assert result.data["count"] == 2
    assert [r["equipment_id"] for r in result.data["records"]] == ["32289", "32291"]
    assert result.data["has_more"] is True
    assert result.page is not None and result.page.next_cursor == "6"


async def test_last_page_has_no_cursor(settings) -> None:
    result = await _search(settings, {"make": "FORD", "limit": 3}, F150_ROWS)

    assert result.data["count"] == 3
    assert result.data["has_more"] is False
    assert result.page is not None and result.page.next_cursor is None


async def test_no_matches_is_an_empty_result_with_scope(settings) -> None:
    result = await _search(settings, {"make": "NOSUCH"}, [])

    assert result.data["count"] == 0
    assert result.data["records"] == []
    assert result.primitives == []
    assert result.data["scope"]
    assert result.page is not None and result.page.next_cursor is None


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"limit": 5},
        {"make": "FORD", "sold_from": "2026-02-01", "sold_to": "2026-01-01"},
        {"make": "FO'RD"},
        {"model": "F150' or 1=1 --"},
        {"make": "FORD", "limit": 101},
        {"make": "FORD", "offset": 10_001},
        {"year": 1800},
        {"sold_to": "9999-12-31"},
        {"make": "FORD", "vin": "x"},
        {"make": "FORD", "price_forecast": True},
    ],
)
def test_invalid_options_are_rejected(options) -> None:
    with pytest.raises(ValidationError):
        FleetSalesOptions.model_validate(options)


@pytest.mark.parametrize(
    "row",
    [
        {**F150_ROWS[0], "sale_price": "0"},
        {**F150_ROWS[0], "sale_price": None},
        {**F150_ROWS[0], "sale_price": "11450.456"},
        {**F150_ROWS[0], "sale_price": "n/a"},
        {**F150_ROWS[0], "equip_id": None},
        {**F150_ROWS[0], "sale_date": None},
        {**F150_ROWS[0], "sale_date": "not a date"},
        {**F150_ROWS[0], "year": "nineteen"},
    ],
)
async def test_malformed_rows_fail_instead_of_being_dropped(settings, row) -> None:
    with pytest.raises(UpstreamError):
        await _search(settings, {"make": "FORD"}, [row])


async def test_repeated_sale_identity_fails(settings) -> None:
    with pytest.raises(UpstreamError, match="repeated sale identity"):
        await _search(settings, {"make": "FORD"}, [F150_ROWS[0], F150_ROWS[0]])


async def test_non_list_payload_fails(settings) -> None:
    with pytest.raises(UpstreamError):
        await _search(settings, {"make": "FORD"}, {"error": True})


async def test_upstream_client_error_is_reported(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "not found"})

    http = _gateway(settings, handler)
    try:
        with pytest.raises(UpstreamRejected):
            await call_adapter(_adapter(http), "equipment-sales.search", {"make": "FORD"})
    finally:
        await http.close()


@pytest.mark.parametrize(
    "metadata",
    [
        {**METADATA, "licenseId": "CC_BY"},
        {**METADATA, "id": "abcd-1234"},
        {"id": DATASET_ID, "licenseId": "PUBLIC_DOMAIN"},
    ],
)
async def test_changed_dataset_terms_or_identity_stop_the_call(settings, metadata) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(UpstreamError):
        await _search(settings, {"make": "FORD"}, F150_ROWS, metadata=metadata, seen=seen)
    assert all(request.url.path.startswith("/api/views/") for request in seen)


async def test_requests_to_the_publisher_are_spaced(settings) -> None:
    stamps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stamps.append(time.monotonic())
        if request.url.path.startswith("/api/views/"):
            return httpx.Response(200, json=METADATA)
        return httpx.Response(200, json=[])

    http = _gateway(settings, handler)
    try:
        adapter = FleetSalesAdapter(http, min_interval_seconds=0.2)
        await call_adapter(adapter, "equipment-sales.search", {"make": "FORD"})
    finally:
        await http.close()

    assert len(stamps) == 2
    assert stamps[1] - stamps[0] >= 0.19


def test_descriptor_and_factory() -> None:
    [adapter] = build_adapters(HttpGateway.__new__(HttpGateway))
    assert adapter.provider_id == "fleet-sales"
    assert adapter.primitive_capabilities() == {"equipment-sales.search"}
    schema = adapter.capability("equipment-sales.search").input_model.model_json_schema()
    assert set(schema["properties"]) == {
        "make",
        "model",
        "year",
        "sold_from",
        "sold_to",
        "limit",
        "offset",
    }
    assert schema["additionalProperties"] is False
    assert adapter.descriptor.license is not None and "Public Domain" in adapter.descriptor.license
