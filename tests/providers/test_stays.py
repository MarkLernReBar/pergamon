from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.stays import (
    AccommodationDetailOptions,
    AccommodationSearchOptions,
    OperatingSeasonOptions,
    StaysAdapter,
    build_adapters,
)

SELF = "https://tourism.api.opendatahub.com/v1/Accommodation/AAAA1111BBBB2222"

HOTEL = {
    "Id": "AAAA1111BBBB2222",
    "Self": SELF,
    "Active": True,
    "Source": "lts",
    "Shortname": "HOTEL EXAMPLE",
    "AccoDetail": {
        "en": {
            "Zip": "39100",
            "City": "Bolzano Bozen",
            "Name": "Hotel Example",
            "Phone": "+39 000 000000",
            "Street": "Example Street 1",
        }
    },
    "AccoTypeId": "HotelPension",
    "AccoCategoryId": "3stars",
    "Altitude": 249.0,
    "Latitude": 46.48,
    "Longitude": 11.33,
    "LocationInfo": {
        "MunicipalityInfo": {"Name": {"en": "Bolzano/Bozen"}},
        "RegionInfo": {"Name": {"en": "Bolzano/Bozen and environs"}},
        "TvInfo": {"Name": {"en": "Bolzano/Bozen"}},
    },
    "Features": [{"Id": "f1", "Name": "Sauna"}],
    "AccoOverview": {"MaxPersons": 0},
    "HasRoom": True,
    "HasApartment": False,
    "LicenseInfo": {"License": "CC0", "ClosedData": False, "LicenseHolder": "https://www.lts.it"},
    "_Meta": {"LastUpdate": "2026-12-13T00:42:14+00:00"},
}
CLOSED = {
    **HOTEL,
    "Id": "CCCC3333DDDD4444",
    "LicenseInfo": {"License": "Closed", "ClosedData": True},
}
SWISS = {
    **HOTEL,
    "Id": "EEEE5555FFFF6666",
    "Source": "discoverswiss",
    "AccoOverview": {"MaxPersons": 60},
    "LicenseInfo": {"License": "CC BY", "ClosedData": False},
}


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def envelope(items: list[dict[str, object]], *, total: int | None = None, more: bool = False):
    return {
        "TotalResults": len(items) if total is None else total,
        "CurrentPage": 1,
        "NextPage": "https://tourism.api.opendatahub.com/v1/x?pagenumber=2" if more else None,
        "Items": items,
    }


async def test_search_sends_documented_filters_and_maps_record(settings) -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/Accommodation"
        seen.update(request.url.params)
        return httpx.Response(200, json=envelope([HOTEL, CLOSED], total=21, more=True))

    http = gateway(settings, handler)
    result = await call_adapter(
        StaysAdapter(http),
        "accommodations.search",
        {
            "query": "Bolzano",
            "accommodation_type": "camping",
            "latitude": 46.5,
            "longitude": 11.35,
            "radius_m": 20000,
            "limit": 2,
            "page": 3,
        },
    )
    await http.close()

    assert seen["source"] == "lts"
    assert seen["searchfilter"] == "Bolzano"
    assert seen["typefilter"] == "8"
    assert (seen["latitude"], seen["longitude"], seen["radius"]) == ("46.5", "11.35", "20000")
    assert (seen["pagesize"], seen["pagenumber"]) == ("2", "3")
    assert "availabilitycheck" not in seen
    assert result.data["count"] == 1
    assert result.data["excluded_closed_data"] == 1
    record = result.data["accommodations"][0]
    assert record["name"] == "Hotel Example"
    assert record["city"] == "Bolzano Bozen"
    assert record["municipality"] == "Bolzano/Bozen"
    assert record["features"] == ["Sauna"]
    assert record["max_persons"] is None
    assert record["license"] == "CC0"
    assert "Phone" not in str(record) and "000000" not in str(record)
    assert result.data["limits"]["live_availability"] is False
    assert result.data["limits"]["prices"] is False
    assert result.page is not None
    assert (result.page.next_cursor, result.page.total) == ("4", 21)
    assert "tourism.api.opendatahub.com/v1/Accommodation" in result.source_urls[0]
    place = result.primitives[0]
    assert place.kind == "place"
    assert place.address == "Example Street 1, 39100 Bolzano Bozen"
    assert place.place_type == "accommodation"


async def test_search_reports_published_capacity(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["source"] == "discoverswiss"
        return httpx.Response(200, json=envelope([SWISS]))

    http = gateway(settings, handler)
    result = await call_adapter(
        StaysAdapter(http), "accommodations.search", {"source": "discoverswiss"}
    )
    await http.close()

    assert result.data["accommodations"][0]["max_persons"] == 60
    assert result.data["accommodations"][0]["license"] == "CC BY"
    assert result.page is not None and result.page.next_cursor is None


async def test_detail_reads_one_record_and_maps_missing_to_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/Accommodation/AAAA1111BBBB2222":
            assert request.url.params["language"] == "en"
            return httpx.Response(200, json=HOTEL)
        if request.url.path == "/v1/Accommodation/CCCC3333DDDD4444":
            return httpx.Response(200, json=CLOSED)
        return httpx.Response(404, json={"status": 404})

    http = gateway(settings, handler)
    adapter = StaysAdapter(http)
    found = await call_adapter(
        adapter, "accommodations.detail", {"accommodation_id": "AAAA1111BBBB2222"}
    )
    assert found.data["accommodation"]["id"] == "AAAA1111BBBB2222"
    assert found.primitives[0].url == SELF
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "accommodations.detail", {"accommodation_id": "ZZZZ0000YYYY"})
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            adapter, "accommodations.detail", {"accommodation_id": "CCCC3333DDDD4444"}
        )
    await http.close()


async def test_seasons_flag_overlap_without_dropping_rows(settings) -> None:
    poi = {
        "Id": "urn:odhactivitypoi:dss:slope:12_1",
        "Self": "https://tourism.api.opendatahub.com/v1/ODHActivityPoi/urn%3Aodhactivitypoi%3Adss%3Aslope%3A12_1",
        "Shortname": "2000",
        "Detail": {"en": {"Title": "Slope 2000"}},
        "OperationSchedule": [
            {
                "Start": "2026-12-05T00:00:00",
                "Stop": "2027-03-29T00:00:00",
                "OperationscheduleName": {"en": "winterseason"},
            },
            {
                "Start": "2026-06-01T00:00:00",
                "Stop": "2026-09-30T00:00:00",
                "OperationscheduleName": {"en": "summerseason"},
            },
        ],
        "LicenseInfo": {"License": "CC0", "ClosedData": False},
    }
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/ODHActivityPoi"
        seen.update(request.url.params)
        return httpx.Response(
            200, json=envelope([poi, {**poi, "Id": "closed", "LicenseInfo": {"ClosedData": True}}])
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        StaysAdapter(http),
        "operating_seasons.search",
        {"query": "slope", "window_start": "2026-12-20", "window_end": "2026-12-27"},
    )
    await http.close()

    assert seen["rawfilter"] == "isnotnull(OperationSchedule.0)"
    assert seen["searchfilter"] == "slope"
    assert result.data["count"] == 1
    assert result.data["excluded_closed_data"] == 1
    schedules = result.data["seasons"][0]["schedules"]
    assert [(s["name"], s["overlaps_window"]) for s in schedules] == [
        ("winterseason", True),
        ("summerseason", False),
    ]
    assert schedules[0]["start"] == "2026-12-05" and schedules[0]["stop"] == "2027-03-29"
    event = result.primitives[0]
    assert event.kind == "event"
    assert event.start_at is not None and event.start_at.date().isoformat() == "2026-12-05"


async def test_seasons_without_window_leave_overlap_unknown(settings) -> None:
    poi = {
        "Id": "p1",
        "Shortname": "Lift",
        "OperationSchedule": [{"Start": "2026-12-05T00:00:00", "Stop": "2027-03-29T00:00:00"}],
    }
    http = gateway(settings, lambda request: httpx.Response(200, json=envelope([poi])))
    result = await call_adapter(StaysAdapter(http), "operating_seasons.search", {})
    await http.close()
    assert result.data["seasons"][0]["schedules"][0]["overlaps_window"] is None


@pytest.mark.parametrize(
    ("model", "options"),
    [
        (AccommodationSearchOptions, {"latitude": 46.5}),
        (AccommodationSearchOptions, {"latitude": 46.5, "longitude": 11.3}),
        (AccommodationSearchOptions, {"accommodation_type": "castle"}),
        (AccommodationSearchOptions, {"limit": 51}),
        (AccommodationSearchOptions, {"availability": True}),
        (AccommodationDetailOptions, {"accommodation_id": "../x"}),
        (OperatingSeasonOptions, {"window_start": "2026-12-20"}),
        (OperatingSeasonOptions, {"window_start": "2026-12-28", "window_end": "2026-12-20"}),
    ],
)
def test_invalid_options_are_rejected(model, options) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(options)


async def test_upstream_errors_and_malformed_bodies_are_not_hidden(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("source") == "discoverswiss":
            return httpx.Response(200, json={"TotalResults": 0})
        return httpx.Response(400, json={"title": "Bad Request"})

    http = gateway(settings, handler)
    adapter = StaysAdapter(http)
    with pytest.raises(UpstreamRejected):
        await call_adapter(adapter, "accommodations.search", {})
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "accommodations.search", {"source": "discoverswiss"})
    await http.close()


def test_descriptor_declares_limits_and_registers_one_adapter(settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapters = build_adapters(http)
    assert [adapter.provider_id for adapter in adapters] == ["odh-stays"]
    descriptor = adapters[0].descriptor
    assert {c.id for c in descriptor.capabilities} == {
        "accommodations.search",
        "accommodations.detail",
        "operating_seasons.search",
    }
    assert "No live availability" in descriptor.description


@pytest.mark.parametrize("capability", ["accommodations.search", "operating_seasons.search"])
async def test_rows_without_an_id_are_not_an_empty_answer(settings, capability) -> None:
    changed = [{"Code": "A1", "LicenseInfo": {"ClosedData": False}}]
    for items, error in (([], False), (changed, True)):
        http = gateway(settings, lambda _, items=items: httpx.Response(200, json=envelope(items)))
        if error:
            with pytest.raises(UpstreamError, match="could be read"):
                await call_adapter(StaysAdapter(http), capability, {})
        else:
            result = await call_adapter(StaysAdapter(http), capability, {})
            assert result.primitives == [] and "note" not in result.data
        await http.close()
