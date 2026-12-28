from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.listed_homes import ListedHomesAdapter

HUD_META = {
    "name": "FHA Single Family REO Properties For Sale",
    "editingInfo": {"dataLastEditDate": 1792776644938},
}
HUD_ROWS = {
    "exceededTransferLimit": True,
    "features": [
        {
            "attributes": {
                "OBJECTID": 1,
                "CASE_NUM": "011-662347",
                "ADDRESS": "2220 E TUSCALOOSA A                ",
                "CITY": "GADSDEN",
                "STATE_CODE": "AL",
                "DISPLAY_ZIP_CODE": 35904,
                "MAP_LATITUDE": 34.028436,
                "MAP_LONGITUDE": -86.03811,
                "DATE_ACQUIRED": 1713225600000,
                "DATE_CLOSED": None,
            }
        },
        {
            "attributes": {
                "OBJECTID": 2,
                "CASE_NUM": "021-100001",
                "ADDRESS": "5 MAIN ST",
                "CITY": "BOSTON",
                "STATE_CODE": "MA",
                "DISPLAY_ZIP_CODE": 2101,
                "MAP_LATITUDE": None,
                "MAP_LONGITUDE": None,
                "DATE_ACQUIRED": None,
            }
        },
    ],
}
LOTTERIES = [
    {
        "lottery_id": "7752",
        "lottery_name": "129 Mcdonald Avenue Apartments",
        "lottery_status": "Active",
        "development_type": "Rental",
        "lottery_start_date": "2026-12-04T00:00:00.000",
        "lottery_end_date": "2026-12-28T00:00:00.000",
        "unit_count": "6",
        "borough": "BK",
        "postcode": "11218",
        "latitude": "40.6515717",
        "longitude": "-73.9808697",
    }
]
BUILDINGS = [
    {
        "lottery_id": "7752",
        "house_number": "129",
        "street_name": "McDonald Ave",
        "borough": "BK",
        "address_zipcode": "11218",
    }
]


def adapter_for(settings, handler) -> tuple[ListedHomesAdapter, HttpGateway]:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return ListedHomesAdapter(http), http


async def test_reo_budget_applies_to_both_required_reads(settings) -> None:
    from pergamon.config import Settings
    from pergamon.providers.factory import build_adapters

    seen: list[float] = []

    def read(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"]["read"])
        body = HUD_ROWS if request.url.path.endswith("/query") else HUD_META
        return httpx.Response(200, json=body)

    for configured in (Settings.model_construct(), settings):
        http = HttpGateway(configured, transport=httpx.MockTransport(read), resolve_dns=False)
        try:
            adapter = next(
                a for a in build_adapters(configured, http) if a.provider_id == "listed-homes"
            )
            result = await call_adapter(adapter, "reo.search", {"state": "AL", "limit": 2})
            assert len(result.primitives) == 2
            assert seen[-2:] == [configured.timeout_for("listed-homes")] * 2
        finally:
            await http.close()
    assert seen == [110.0, 110.0] + [settings.request_timeout_seconds] * 2


async def test_reo_search_maps_snapshot_rows_without_inventing_a_price(settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json=HUD_ROWS if request.url.path.endswith("/query") else HUD_META
        )

    adapter, http = adapter_for(settings, handler)
    result = await call_adapter(
        adapter, "reo.search", {"state": "al", "city": "O'Fallon", "limit": 2}
    )
    await http.close()

    query = seen[1]
    assert query.url.host == "services.arcgis.com"
    assert query.url.path.endswith("/SF_REO/FeatureServer/0/query")
    assert query.url.params["where"] == "1=1 AND STATE_CODE='AL' AND UPPER(CITY)='O''FALLON'"
    assert query.url.params["resultRecordCount"] == "2"
    assert query.url.params["orderByFields"] == "OBJECTID"
    first, second = result.data["homes"]
    assert first["address"] == "2220 E TUSCALOOSA A, GADSDEN, AL 35904"
    assert first["case_number"] == "011-662347"
    assert first["date_acquired"] == "2024-04-16"
    assert first["list_price"] is None
    assert second["zip_code"] == "02101"
    assert second["latitude"] is None
    assert result.data["layer_last_edited"].startswith("2026-10-")
    assert any("not confirmation" in text for text in result.data["limitations"])
    assert result.page is not None and result.page.next_cursor == "2"
    assert result.primitives[0].identifiers == {"fha_case_number": "011-662347"}
    assert result.primitives[0].kind == "place"
    assert len(result.source_urls) == 2


async def test_reo_last_page_has_no_cursor(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = (
            {"features": HUD_ROWS["features"][:1]}
            if request.url.path.endswith("/query")
            else HUD_META
        )
        return httpx.Response(200, json=body)

    adapter, http = adapter_for(settings, handler)
    result = await call_adapter(adapter, "reo.search", {"zip_code": "35904", "offset": 4})
    await http.close()
    assert result.page is not None and result.page.next_cursor is None


async def test_reo_arcgis_error_body_is_an_upstream_failure(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/query"):
            return httpx.Response(200, json={"error": {"code": 400, "message": "bad"}})
        return httpx.Response(200, json=HUD_META)

    adapter, http = adapter_for(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "reo.search", {})
    await http.close()


async def test_reo_row_without_case_number_fails_rather_than_dropping(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        rows = {"features": [{"attributes": {"OBJECTID": 9, "ADDRESS": "1 A ST"}}]}
        return httpx.Response(200, json=rows if request.url.path.endswith("/query") else HUD_META)

    adapter, http = adapter_for(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "reo.search", {})
    await http.close()


async def test_reo_upstream_http_error(settings) -> None:
    adapter, http = adapter_for(settings, lambda request: httpx.Response(404))
    with pytest.raises(UpstreamRejected):
        await call_adapter(adapter, "reo.search", {})
    await http.close()


@pytest.mark.parametrize(
    "options",
    [
        {"state": "Texas"},
        {"zip_code": "1234"},
        {"city": "x'; DROP"},
        {"limit": 101},
        {"offset": -1},
        {"unknown": 1},
    ],
)
def test_reo_rejects_invalid_options(options) -> None:
    from pergamon.providers.listed_homes import ReoOptions

    with pytest.raises(ValidationError):
        ReoOptions.model_validate(options)


async def test_lotteries_default_to_active_and_join_building_addresses(settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=LOTTERIES if "vy5i-a666" in request.url.path else BUILDINGS)

    adapter, http = adapter_for(settings, handler)
    result = await call_adapter(adapter, "housing-lotteries.search", {"borough": "BK", "limit": 1})
    await http.close()

    assert seen[0].url.host == "data.cityofnewyork.us"
    assert seen[0].url.params["$where"] == "lottery_status='Active' AND borough='BK'"
    assert seen[0].url.params["$limit"] == "1"
    assert seen[1].url.params["$where"] == "lottery_id in ('7752')"
    row = result.data["lotteries"][0]
    assert row["lottery_id"] == "7752"
    assert row["addresses"] == ["129 McDonald Ave, Brooklyn, NY 11218"]
    assert row["applications_open"] == "2026-12-04"
    assert row["applications_close"] == "2026-12-28"
    assert row["price"] is None
    assert any("Active" in text for text in result.data["limitations"])
    event = result.primitives[0]
    assert event.kind == "event"
    assert event.start_at is not None and event.start_at.utcoffset() is not None
    assert event.identifiers == {"housing_connect_lottery_id": "7752"}
    assert result.page is not None and result.page.next_cursor == "1"
    assert len(result.source_urls) == 2


async def test_lotteries_without_status_filter_and_empty_page(settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    adapter, http = adapter_for(settings, handler)
    result = await call_adapter(adapter, "housing-lotteries.search", {"status": None})
    await http.close()

    assert "$where" not in seen[0].url.params
    assert len(seen) == 1
    assert result.data["count"] == 0
    assert result.page is not None and result.page.next_cursor is None


async def test_lottery_without_building_rows_keeps_zip_only_location(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=LOTTERIES if "vy5i-a666" in request.url.path else [])

    adapter, http = adapter_for(settings, handler)
    result = await call_adapter(adapter, "housing-lotteries.search", {})
    await http.close()
    assert result.data["lotteries"][0]["addresses"] == []
    assert result.primitives[0].location == "11218"


async def test_lottery_with_non_numeric_id_is_rejected_not_interpolated(settings) -> None:
    bad = [{**LOTTERIES[0], "lottery_id": "1') or ('1'='1"}]
    adapter, http = adapter_for(settings, lambda request: httpx.Response(200, json=bad))
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "housing-lotteries.search", {})
    await http.close()


def test_lottery_options_reject_unknown_status() -> None:
    from pergamon.providers.listed_homes import LotteryOptions

    with pytest.raises(ValidationError):
        LotteryOptions.model_validate({"status": "Open'; --"})


async def test_x8_homes_offered_are_not_homes_owned_or_managed(settings) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "arcgis" in request.url.host:
            return httpx.Response(200, json=HUD_ROWS if path.endswith("/query") else HUD_META)
        rows = LOTTERIES if "lottery_status" in str(request.url.params) else BUILDINGS
        return httpx.Response(200, json=rows)

    adapter, http = adapter_for(settings, answer)
    homes = await call_adapter(adapter, "reo.search", {"state": "AL"})
    lotteries = await call_adapter(adapter, "housing-lotteries.search", {"borough": "BK"})
    await http.close()
    assert "how many homes any company owns or manages" in " ".join(homes.data["limitations"])
    assert homes.primitives[0].updated_at.date().isoformat() == "2026-10-23"
    assert "not how many homes a developer owns" in " ".join(lotteries.data["limitations"])
    assert "It offers 6 homes." in lotteries.primitives[0].summary


async def test_x5_lotteries_are_kept_when_their_addresses_cannot_be_read(settings) -> None:
    status = 403

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("vy5i-a666.json"):
            return httpx.Response(200, json=LOTTERIES)
        return httpx.Response(status, json=BUILDINGS)

    adapter, http = adapter_for(settings, handler)
    try:
        result = await call_adapter(adapter, "housing-lotteries.search", {})
        assert result.partial
        assert [row["lottery_id"] for row in result.data["lotteries"]] == ["7752"]
        assert result.data["lotteries"][0]["addresses"] == []
        assert "addresses could not be read now" in result.data["limitations"][0]
        status = 200
        whole = await call_adapter(adapter, "housing-lotteries.search", {})
        assert not whole.partial and whole.data["lotteries"][0]["addresses"]
        assert "could not be read" not in " ".join(whole.data["limitations"])
    finally:
        await http.close()
