from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.licenses_sources import (
    BusinessesSearchOptions,
    BusinessLicensesAdapter,
    build_adapters,
)

CHICAGO_ROW = {
    "license_id": "3070083",
    "account_number": "8970",
    "legal_name": "COMPASS GROUP USA, INC.",
    "doing_business_as_name": "STARBUCKS",
    "address": "320 E SUPERIOR ST 1ST",
    "city": "CHICAGO",
    "state": "IL",
    "zip_code": "60611",
    "license_description": "Retail Food Establishment",
    "license_status": "AAI",
    "license_start_date": "2026-04-16T00:00:00.000",
}

SEATTLE_ROW = {
    "city_account_number": "0007748490686809",
    "business_legal_name": "ADAEPT LLC",
    "trade_name": "ADAEPT",
    "ownership_type": "LLC - Multi Member",
    "naics_code": "311920",
    "naics_description": "Coffee and Tea Manufacturing",
    "license_start_date": "20230417",
    "street_address": "4528 33RD AVE S",
    "city": "SEATTLE",
    "state": "WA",
    "zip": "98118-1602",
}

AUSTIN_ROWS = [
    {
        "facility_id": "10642547",
        "restaurant_name": "Bush's Chicken",
        "address": "9815  BRODIE  LN AUSTIN, TX 78748",
        "zip_code": "78748",
        "inspection_date": "2025-05-01T00:00:00.000",
        "process_description": "Routine Inspection",
        "inspectionid": "1504897",
    },
    {
        "facility_id": "10642547",
        "restaurant_name": "Bush's Chicken",
        "address": "9815  BRODIE  LN AUSTIN, TX 78748",
        "zip_code": "78748",
        "inspection_date": "2026-11-06T00:00:00.000",
        "process_description": "Follow-up Inspection",
        "inspectionid": "1532636",
    },
]


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_chicago_search_builds_records_and_primitives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.cityofchicago.org"
        assert request.url.path == "/resource/r5kz-chrr.json"
        params = request.url.params
        assert "doing_business_as_name" in params["$select"]
        assert "upper(doing_business_as_name)" in params["$where"]
        assert "upper(legal_name)" in params["$where"]
        assert "like '%STARBUCK%'" in params["$where"]
        assert 'license_status="AAI"' in params["$where"]
        return httpx.Response(200, json=[CHICAGO_ROW])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "chicago", "query": "Starbuck", "limit": 3},
    )
    await http.close()

    assert result.data["count"] == len(result.primitives) == 1
    record = result.data["records"][0]
    assert record["name"] == "STARBUCKS"
    assert record["legal_name"] == "COMPASS GROUP USA, INC."
    assert record["status"] == "AAI"
    assert record["registration_date"] == "2026-04-16"
    assert record["location"] == "CHICAGO, IL, 60611"
    assert record["industry"] == "Retail Food Establishment"
    assert record["record_url"] == "https://data.cityofchicago.org/resource/r5kz-chrr"
    primitive = result.primitives[0]
    assert primitive.identifiers["license_id"] == "3070083"
    assert primitive.identifiers["account_number"] == "8970"
    assert primitive.attributes["status"] == "AAI"
    assert primitive.jurisdiction == "Chicago, Illinois"
    assert result.license == "City of Chicago Data Portal terms of use"
    assert result.attribution == "City of Chicago"


async def test_seattle_composite_id_and_legal_form(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "cos-data.seattle.gov"
        assert "upper(trade_name)" in request.url.params["$where"]
        assert "naics_description" in request.url.params["$select"]
        return httpx.Response(200, json=[SEATTLE_ROW])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "seattle", "query": "Adaept, L.L.C."},
    )
    await http.close()

    record = result.data["records"][0]
    assert record["id"] == "0007748490686809:4528 33RD AVE S"
    assert record["legal_form"] == "LLC - Multi Member"
    assert result.primitives[0].identifiers["naics_code"] == "311920"


async def test_austin_keeps_latest_inspection_per_facility(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=AUSTIN_ROWS))
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "austin", "query": "Chicken"},
    )
    await http.close()

    assert result.data["count"] == len(result.primitives) == 1
    record = result.data["records"][0]
    assert record["id"] == "10642547"
    assert record["identifiers"]["inspection_id"] == "1532636"


async def test_industry_filter_narrows_where(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params["$where"]
        assert "primary_naics_description" in where
        assert "like upper('%restaurant%')" in where
        return httpx.Response(200, json=[])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "los-angeles", "query": "Coffee", "industry": "restaurant"},
    )
    await http.close()
    assert result.data["count"] == 0


async def test_industry_rejected_where_unsupported(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    with pytest.raises(ValidationError, match="does not support an industry filter"):
        await call_adapter(
            BusinessLicensesAdapter(http),
            "businesses.search",
            {"site": "colorado", "query": "Brewing", "industry": "Brewery"},
        )
    await http.close()


async def test_like_wildcards_and_quotes_are_sanitized(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params["$where"]
        assert "like '%FFEINCY%'" in where
        assert "_" not in where.replace("business_name", "").replace("dba_trade_name", "").replace(
            "license_status", ""
        )
        return httpx.Response(200, json=[])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "new-york", "query": "co_ffeincy%'\""},
    )
    await http.close()
    assert result.data["count"] == 0


async def test_empty_result_has_no_cursor(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    result = await call_adapter(
        BusinessLicensesAdapter(http), "businesses.search", {"site": "washington", "query": "zzz"}
    )
    await http.close()
    assert result.data["records"] == []
    assert result.page is not None and result.page.next_cursor is None
    assert result.page.total == 0


async def test_full_page_advances_offset_cursor(settings) -> None:
    rows = [
        SEATTLE_ROW | {"city_account_number": str(number), "trade_name": name}
        for number, name in enumerate(("ADAEPT CAFES", "Other", "ADAEPT", "ADAEPT INC"))
    ]
    http = _gateway(settings, lambda request: httpx.Response(200, json=rows))
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "seattle", "query": "Adaept", "limit": 1, "offset": 1},
    )
    await http.close()
    assert result.page is not None and result.page.next_cursor == "2"
    # The second row fits by its legal name.
    assert result.page.total == 4
    assert result.data["records"][0]["name_match"] == "same_but_ending_or_short_form"


async def test_upstream_error_is_raised(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(500, json={"error": True}))
    with pytest.raises(UpstreamError):
        await call_adapter(
            BusinessLicensesAdapter(http), "businesses.search", {"site": "chicago", "query": "x"}
        )
    await http.close()


async def test_non_array_payload_is_rejected(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={"error": "boom"}))
    with pytest.raises(UpstreamError, match="array"):
        await call_adapter(
            BusinessLicensesAdapter(http), "businesses.search", {"site": "chicago", "query": "x"}
        )
    await http.close()


async def test_query_without_searchable_characters_is_rejected(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    with pytest.raises(ValidationError, match="no searchable characters"):
        await call_adapter(
            BusinessLicensesAdapter(http), "businesses.search", {"site": "chicago", "query": "___%"}
        )
    await http.close()


def test_options_validation() -> None:
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="portland", query="coffee")
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="coffee", limit=500)
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="coffee", unknown="x")
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="coffee\n")
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="")


async def test_build_adapters_exposes_shared_capability(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapters = build_adapters(http)
    await http.close()
    assert [adapter.provider_id for adapter in adapters] == ["business-licenses"]
    adapter = adapters[0]
    capability_ids = [capability.id for capability in adapter.descriptor.capabilities]
    assert capability_ids == [
        "businesses.search",
        "contractors.washington",
        "contractors.permits",
        "pest_control_licenses.search",
    ]
    assert adapter.primitive_capabilities() == set(capability_ids)
    assert adapter.capability("businesses.search").input_model.model_validate(
        {"site": "chicago", "query": "x"}
    ).site == "chicago"


async def test_austin_rows_without_a_facility_are_not_an_empty_answer(settings) -> None:
    rows = [{key: value for key, value in AUSTIN_ROWS[0].items() if key != "facility_id"}]
    options = {"site": "austin", "query": "Chicken"}
    http = _gateway(settings, lambda request: httpx.Response(200, json=rows))
    with pytest.raises(UpstreamError, match="Missing establishment identifier"):
        await call_adapter(BusinessLicensesAdapter(http), "businesses.search", options)
    await http.close()

    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    result = await call_adapter(BusinessLicensesAdapter(http), "businesses.search", options)
    await http.close()
    assert result.data["records"] == []
