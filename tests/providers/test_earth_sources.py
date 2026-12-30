from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.earth_sources import (
    CoopsStationsOptions,
    CoopsWaterLevelOptions,
    EonetAdapter,
    EonetEventsOptions,
    NoaaCoopsAdapter,
    PhotonAdapter,
    PhotonSearchOptions,
    UsgsWaterAdapter,
    ZippopotamAdapter,
    build_adapters,
)

PHOTON_SEARCH = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {
                "osm_type": "R",
                "osm_id": 62487,
                "type": "city",
                "name": "Heidelberg",
                "state": "Baden-Württemberg",
                "country": "Deutschland",
                "countrycode": "DE",
            },
            "geometry": {"type": "Point", "coordinates": [8.694724, 49.4093582]},
        }
    ],
}

PHOTON_REVERSE = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "properties": {
                "osm_type": "W",
                "osm_id": 346206374,
                "type": "street",
                "name": "Alexanderplatz",
                "street": "Alexanderplatz",
                "postcode": "10178",
                "city": "Berlin",
                "district": "Mitte",
                "country": "Deutschland",
                "countrycode": "DE",
            },
            "geometry": {"type": "Point", "coordinates": [13.4131914, 52.5216438]},
        }
    ],
}


def _gateway(settings: Any, handler: Any) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_photon_search_sends_bias_and_maps_places(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "photon.komoot.io"
        assert request.url.path == "/api/"
        assert request.url.params["q"] == "Heidelberg"
        assert request.url.params["lat"] == "49.41"
        assert request.url.params["lon"] == "8.71"
        assert request.url.params["limit"] == "2"
        return httpx.Response(200, json=PHOTON_SEARCH)

    http = _gateway(settings, handler)
    adapter = PhotonAdapter(http)
    result = await call_adapter(
        adapter,
        "places.search",
        {"query": "Heidelberg", "limit": 2, "latitude": 49.41, "longitude": 8.71},
    )
    await http.close()

    assert result.data["count"] == 1
    place = result.data["places"][0]
    assert place["name"] == "Heidelberg"
    assert place["osm_url"] == "https://www.openstreetmap.org/relation/62487"
    assert place["latitude"] == 49.4093582
    assert result.source_urls[0].startswith("https://photon.komoot.io/api/?")
    assert result.primitives[0].kind == "place"
    assert result.primitives[0].id == "photon:osm/relation/62487"


async def test_photon_reverse_builds_address(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/reverse"
        assert request.url.params["lat"] == "52.5219"
        assert request.url.params["lon"] == "13.4132"
        assert request.url.params["limit"] == "1"
        return httpx.Response(200, json=PHOTON_REVERSE)

    http = _gateway(settings, handler)
    adapter = PhotonAdapter(http)
    result = await call_adapter(
        adapter, "places.reverse", {"latitude": 52.5219, "longitude": 13.4132}
    )
    await http.close()

    place = result.data["places"][0]
    assert place["address"] == "Alexanderplatz, 10178, Berlin, Deutschland"
    assert place["postcode"] == "10178"


def test_photon_requires_paired_bias() -> None:
    with pytest.raises(ValidationError):
        PhotonSearchOptions(query="Berlin", latitude=52.5)


def test_eonet_rejects_invalid_bbox() -> None:
    with pytest.raises(ValidationError):
        EonetEventsOptions(bbox=[10.0, 20.0, 5.0, 30.0])


async def test_eonet_events_sends_filters_and_maps_event(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["category"] == "volcanoes"
        assert request.url.params["status"] == "open"
        assert request.url.params["days"] == "60"
        assert request.url.params["bbox"] == "-125,32,-114,42"
        assert request.url.params["limit"] == "5"
        return httpx.Response(
            200,
            json={
                "events": [
                    {
                        "id": "EONET_27010",
                        "title": "Karangtang Volcano, Indonesia",
                        "description": None,
                        "link": "https://eonet.gsfc.nasa.gov/api/v3/events/EONET_27010",
                        "closed": None,
                        "categories": [{"id": "volcanoes", "title": "Volcanoes"}],
                        "sources": [
                            {
                                "id": "SIVolcano",
                                "url": "https://volcano.si.edu/volcano.cfm?vn=267020",
                            }
                        ],
                        "geometry": [
                            {
                                "magnitudeValue": None,
                                "magnitudeUnit": None,
                                "date": "2026-12-08T00:00:00Z",
                                "type": "Point",
                                "coordinates": [125.4, 4.7],
                            }
                        ],
                    }
                ]
            },
        )

    http = _gateway(settings, handler)
    adapter = EonetAdapter(http)
    result = await call_adapter(
        adapter,
        "events.list",
        {
            "category": "volcanoes",
            "status": "open",
            "days": 60,
            "bbox": [-125.0, 32.0, -114.0, 42.0],
            "limit": 5,
        },
    )
    await http.close()

    event = result.data["events"][0]
    assert event["id"] == "EONET_27010"
    assert event["url"] == "https://volcano.si.edu/volcano.cfm?vn=267020"
    assert event["latest_geometry"]["coordinates"] == [125.4, 4.7]
    assert result.primitives[0].kind == "event"
    assert result.primitives[0].id == "eonet:EONET_27010"
    assert result.primitives[0].start_at is not None


async def test_eonet_categories_lists_ids(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v3/categories"
        return httpx.Response(
            200,
            json={
                "categories": [
                    {"id": "wildfires", "title": "Wildfires", "description": "Fire"},
                ]
            },
        )

    http = _gateway(settings, handler)
    adapter = EonetAdapter(http)
    result = await call_adapter(adapter, "categories.list", {})
    await http.close()

    assert result.data["categories"][0]["id"] == "wildfires"
    assert result.primitives[0].identifiers == {"category": "wildfires"}


async def test_zippopotam_postal_lookup_projects_places(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.zippopotam.us"
        assert request.url.path == "/us/90210"
        return httpx.Response(
            200,
            json={
                "post code": "90210",
                "country": "United States",
                "country abbreviation": "US",
                "places": [
                    {
                        "place name": "Beverly Hills",
                        "longitude": "-118.4065",
                        "latitude": "34.0901",
                        "state": "California",
                        "state abbreviation": "CA",
                    }
                ],
            },
        )

    http = _gateway(settings, handler)
    adapter = ZippopotamAdapter(http)
    result = await call_adapter(adapter, "postal.lookup", {"country": "US", "postal_code": "90210"})
    await http.close()

    place = result.data["places"][0]
    assert place["place_name"] == "Beverly Hills"
    assert place["latitude"] == 34.0901
    assert result.primitives[0].kind == "place"
    assert result.primitives[0].id == "zippopotam:US:90210"


async def test_zippopotam_missing_postal_code_is_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={})

    http = _gateway(settings, handler)
    adapter = ZippopotamAdapter(http)
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "postal.lookup", {"country": "us", "postal_code": "00000"})
    await http.close()


async def test_coops_stations_filters_by_radius(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["type"] == "waterlevels"
        return httpx.Response(
            200,
            json={
                "stations": [
                    {
                        "id": "9414290",
                        "name": "San Francisco",
                        "lat": 37.8063,
                        "lng": -122.4659,
                        "state": "CA",
                        "affiliations": "NWLORTS",
                        "tidal": True,
                        "timezone": "PST",
                    },
                    {
                        "id": "1611400",
                        "name": "Nawiliwili",
                        "lat": 21.9544,
                        "lng": -159.3561,
                        "state": "HI",
                        "affiliations": "NWLON",
                        "tidal": True,
                        "timezone": "HAST",
                    },
                ]
            },
        )

    http = _gateway(settings, handler)
    adapter = NoaaCoopsAdapter(http)
    result = await call_adapter(
        adapter,
        "stations.list",
        {"latitude": 37.81, "longitude": -122.47, "radius_km": 50},
    )
    await http.close()

    assert [station["id"] for station in result.data["stations"]] == ["9414290"]
    assert (result.data["stations"][0]["distance_km"] or 99) < 2
    assert result.primitives[0].kind == "place"
    assert (
        result.primitives[0].url == "https://tidesandcurrents.noaa.gov/stationhome.html?id=9414290"
    )


async def test_coops_observations_send_datum_only_for_water_level(settings) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "id": "9414290",
                    "name": "San Francisco",
                    "lat": "37.8",
                    "lon": "-122.4",
                },
                "data": [
                    {"t": "2026-12-10 00:00", "v": "0.289", "s": "0.065", "f": "1,0,0,0", "q": "p"}
                ],
            },
        )

    http = _gateway(settings, handler)
    adapter = NoaaCoopsAdapter(http)
    water = await call_adapter(
        adapter,
        "water_level.observations",
        {"station": "9414290", "product": "water_level", "datum": "MLLW", "units": "metric"},
    )
    wind = await call_adapter(
        adapter,
        "water_level.observations",
        {"station": "9414290", "product": "wind", "datum": None},
    )
    await http.close()

    assert seen[0].params["datum"] == "MLLW"
    assert "datum" not in seen[1].params
    assert seen[0].params["begin_date"] and seen[0].params["end_date"]
    assert water.data["unit"] == "m"
    assert water.data["observations"][0]["value"] == 0.289
    assert water.data["truncated"] is False
    assert wind.data["unit"] == "m/s"
    assert water.primitives[0].kind == "observation"


def test_coops_rejects_long_window_and_partial_dates() -> None:
    with pytest.raises(ValidationError):
        CoopsWaterLevelOptions(station="9414290", begin_date="2026-01-01", end_date="2026-03-01")
    with pytest.raises(ValidationError):
        CoopsWaterLevelOptions(station="9414290", begin_date="2026-01-01")


def test_coops_stations_requires_paired_center() -> None:
    with pytest.raises(ValidationError):
        CoopsStationsOptions(latitude=37.8)


async def test_coops_unknown_station_error_is_not_empty_success(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": " The station is not a valid station"}},
        )

    http = _gateway(settings, handler)
    adapter = NoaaCoopsAdapter(http)
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "water_level.observations", {"station": "0000000"})
    await http.close()


async def test_usgs_sites_compute_bbox_from_radius(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        bbox = [float(part) for part in request.url.params["bbox"].split(",")]
        assert -77.4 < bbox[0] < -77.3
        assert 38.7 < bbox[1] < 38.8
        assert -77.0 < bbox[2] < -76.8
        assert 39.0 < bbox[3] < 39.2
        assert request.url.params["site_type_code"] == "ST"
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "id": "USGS-01646500",
                            "monitoring_location_number": "01646500",
                            "monitoring_location_name": "POTOMAC RIVER NEAR WASH, DC",
                            "agency_name": "U.S. Geological Survey",
                            "site_type": "Stream",
                            "site_type_code": "ST",
                            "state_name": "Maryland",
                            "county_name": "Montgomery County",
                            "altitude": 12.5,
                        },
                        "geometry": {
                            "type": "Point",
                            "coordinates": [-77.12763888888888, 38.949777777777776],
                        },
                    }
                ]
            },
        )

    http = _gateway(settings, handler)
    adapter = UsgsWaterAdapter(http)
    result = await call_adapter(
        adapter,
        "sites.nearby",
        {"latitude": 38.95, "longitude": -77.13, "radius_km": 20, "site_type_code": "ST"},
    )
    await http.close()

    site = result.data["sites"][0]
    assert site["id"] == "USGS-01646500"
    assert site["url"] == "https://waterdata.usgs.gov/monitoring-location/USGS-01646500/"
    assert result.primitives[0].kind == "place"


async def test_usgs_readings_project_observation(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/ogcapi/v1/collections/latest-continuous/items"
        assert request.url.params["monitoring_location_id"] == "USGS-01646500"
        assert request.url.params["parameter_code"] == "00060"
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "time_series_id": "66a4e3fb8abe42fcb0942b5c0fe98f68",
                            "monitoring_location_id": "USGS-01646500",
                            "parameter_code": "00060",
                            "statistic_id": "00011",
                            "time": "2026-12-11T21:50:00+00:00",
                            "value": "10600",
                            "unit_of_measure": "ft^3/s",
                            "approval_status": "Provisional",
                            "qualifier": None,
                        },
                        "id": "f032026f-3e25-44de-aa0a-b09b3d388862",
                    }
                ]
            },
        )

    http = _gateway(settings, handler)
    adapter = UsgsWaterAdapter(http)
    result = await call_adapter(
        adapter,
        "readings.latest",
        {"monitoring_location_id": "USGS-01646500", "parameter_code": "00060"},
    )
    await http.close()

    reading = result.data["readings"][0]
    assert reading["value"] == 10600.0
    assert reading["unit"] == "ft^3/s"
    assert reading["url"].endswith("#parameterCode=00060&time=latest")
    assert result.primitives[0].kind == "observation"
    assert result.primitives[0].unit == "ft^3/s"


async def test_malformed_upstream_payload_raises(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    http = _gateway(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(EonetAdapter(http), "events.list", {})
    with pytest.raises(UpstreamError):
        await call_adapter(PhotonAdapter(http), "places.search", {"query": "Berlin"})
    await http.close()


def test_build_adapters_registers_five_earth_providers(settings) -> None:
    http = HttpGateway(settings, transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    adapters = build_adapters(http)
    assert [adapter.provider_id for adapter in adapters] == [
        "photon",
        "zippopotam",
        "eonet",
        "noaa-coops",
        "usgs-water",
    ]
    assert all(adapter.descriptor.license for adapter in adapters)


async def test_usgs_removes_bbox_corners_and_sorts_before_limiting(settings) -> None:
    # At this latitude the corner is inside the publisher's ten-kilometre
    # bounding rectangle but roughly 12.7 km from the requested point.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "features": [
                    {
                        "properties": {"id": "USGS-" + code, "monitoring_location_name": code},
                        "geometry": {"type": "Point", "coordinates": point},
                    }
                    for code, point in [
                        ("11111", [-104.895, 40.481]),
                        ("22222", [-105, 40.46]),
                        ("33333", [-105, 40.41]),
                    ]
                ]
            },
        )

    http = _gateway(settings, handler)
    try:
        result = await call_adapter(
            UsgsWaterAdapter(http),
            "sites.nearby",
            {"latitude": 40.4, "longitude": -105, "radius_km": 10, "limit": 2},
        )
    finally:
        await http.close()
    assert result.data["screened"] == 3
    assert result.data["count"] == 2
    assert [s["id"] for s in result.data["sites"]] == ["USGS-33333", "USGS-22222"]
    assert [p.attributes["distance_km"] for p in result.primitives] == pytest.approx(
        [1.112, 6.672], abs=0.001
    )


STATION = {"station": "9414290"}
CENTER = {"latitude": 38.9, "longitude": -77.0}
USGS_LOCATION = {"monitoring_location_id": "USGS-01646500"}


@pytest.mark.parametrize(
    ("adapter_type", "capability", "options", "key", "row"),
    [
        (PhotonAdapter, "places.search", {"query": "Berlin"}, "features", {"props": {}}),
        (
            ZippopotamAdapter,
            "postal.lookup",
            {"country": "US", "postal_code": "90210"},
            "places",
            {"name": "Beverly Hills"},
        ),
        (
            ZippopotamAdapter,
            "city.postal_codes",
            {"country": "US", "state": "ca", "city": "Beverly Hills"},
            "places",
            {"zip": "90210"},
        ),
        (EonetAdapter, "events.list", {}, "events", {"name": "Fire"}),
        (EonetAdapter, "categories.list", {}, "categories", {"name": "Fire"}),
        (NoaaCoopsAdapter, "stations.list", {}, "stations", {"stationId": "9414290"}),
        (NoaaCoopsAdapter, "water_level.observations", STATION, "data", {"when": "2026-01-01"}),
        (UsgsWaterAdapter, "sites.nearby", CENTER, "features", {"properties": {"site": "1"}}),
        (UsgsWaterAdapter, "readings.latest", USGS_LOCATION, "features", {"properties": {}}),
    ],
)
async def test_changed_rows_raise_and_an_empty_list_stays_empty(
    settings, adapter_type, capability, options, key, row
) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={key: [row, "text"]}))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(adapter_type(http), capability, options)
    await http.close()
    http = _gateway(settings, lambda request: httpx.Response(200, json={key: []}))
    result = await call_adapter(adapter_type(http), capability, options)
    await http.close()
    assert result.data["count"] == 0
    assert "note" not in result.data


async def test_coops_no_data_message_is_not_a_failure(settings) -> None:
    for message, error in (
        ("No data was found. This product may not be offered.", ResourceNotFound),
        ("Service busy", UpstreamError),
    ):
        body = {"error": {"message": message}}
        http = _gateway(settings, lambda request, body=body: httpx.Response(200, json=body))
        with pytest.raises(error):
            await call_adapter(NoaaCoopsAdapter(http), "water_level.observations", STATION)
        await http.close()
