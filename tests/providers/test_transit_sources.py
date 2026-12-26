from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.transit_sources import (
    AdsbAircraftOptions,
    AdsbLolAdapter,
    AviationWeatherAdapter,
    CityBikesAdapter,
    CityBikesOptions,
    MbtaAdapter,
    MbtaVehicleOptions,
    MetarOptions,
    NhtsaAdapter,
    RecallOptions,
    SwissLocationsOptions,
    SwissTransportAdapter,
    TflAdapter,
    TflBikePointsOptions,
    TflLineStatusOptions,
    VinDecodeOptions,
    build_adapters,
)

NHTSA_DECODE = {
    "Count": 1,
    "Message": "Results returned successfully.",
    "Results": [
        {
            "Make": "HONDA",
            "Model": "Accord",
            "ModelYear": "2003",
            "ManufacturerName": "HONDA MOTOR CO, LTD",
            "Trim": "",
            "Series": "LX",
            "BodyClass": "Sedan/Saloon",
            "VClass": "Four Wheel Drive",
            "EngineCylinders": "4",
            "EngineHP": "240.0",
            "FuelTypePrimary": "Gasoline",
            "PlantCountry": "United States (USA)",
            "ErrorCode": "",
        }
    ],
}

NHTSA_RECALLS = {
    "Count": 1,
    "Message": "Results returned successfully",
    "results": [
        {
            "Manufacturer": "Toyota Motor Engineering & Manufacturing",
            "NHTSACampaignNumber": "20V682000",
            "ReportReceivedDate": "04/11/2020",
            "Component": "FUEL SYSTEM, GASOLINE:DELIVERY:FUEL PUMP",
            "Summary": "Toyota is recalling certain vehicles.",
        }
    ],
}


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def _one_status(lines: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {
            "id": line["id"],
            "name": line["name"],
            "modeName": "tube",
            "disruptions": [],
            "lineStatuses": [
                {
                    "statusSeverity": 10,
                    "statusSeverityDescription": line["status"],
                    "validityPeriods": [
                        {"fromDate": "2026-12-10T15:00:00Z", "toDate": "2026-12-11T15:00:00Z"}
                    ],
                }
            ],
        }
        for line in lines
    ]


async def test_nhtsa_decode_builds_vehicle_entity(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/vehicles/DecodeVinValues/1HGCM82633A004352"
        assert request.url.params["format"] == "json"
        return httpx.Response(200, json=NHTSA_DECODE)

    http = gateway(settings, handler)
    result = await call_adapter(
        NhtsaAdapter(http), "vehicles.decode_vin", {"vin": "1HGCM82633A004352"}
    )
    await http.close()

    vehicle = result.data["vehicle"]
    assert vehicle["make"] == "HONDA"
    assert vehicle["model"] == "Accord"
    assert vehicle["engine_cylinders"] == 4
    assert vehicle["engine_hp"] == 240.0
    assert vehicle["url"].startswith("https://vpic.nhtsa.dot.gov/decoder?VIN=1HGCM82633A")
    assert result.primitives[0].kind == "entity"
    assert result.primitives[0].entity_type == "vehicle"
    assert result.primitives[0].name == "2003 HONDA Accord"


async def test_nhtsa_decode_invalid_vin_is_not_found(settings) -> None:
    empty_row = {key: "" for key in NHTSA_DECODE["Results"][0]}
    empty_row["ErrorCode"] = "12 - VIN not valid"
    payload = {"Count": 1, "Results": [empty_row]}
    http = gateway(settings, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(ResourceNotFound):
        await call_adapter(NhtsaAdapter(http), "vehicles.decode_vin", {"vin": "1HGCM82633A004352"})
    await http.close()


async def test_nhtsa_recalls_parse_dates_and_count(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["make"] == "toyota"
        assert request.url.params["modelYear"] == "2020"
        return httpx.Response(200, json=NHTSA_RECALLS)

    http = gateway(settings, handler)
    result = await call_adapter(
        NhtsaAdapter(http),
        "recalls.by_vehicle",
        {"make": "toyota", "model": "corolla", "model_year": 2020},
    )
    await http.close()

    assert result.data["count"] == 1
    assert len(result.primitives) == result.data["count"]
    event = result.primitives[0]
    assert event.kind == "event"
    assert event.start_at == datetime(2020, 4, 11, tzinfo=UTC)
    assert event.name == "Recall 20V682000: FUEL SYSTEM, GASOLINE:DELIVERY:FUEL PUMP"
    assert event.organizer == "Toyota Motor Engineering & Manufacturing"


async def test_nhtsa_recalls_empty_results_return_count_zero(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json={"Count": 0, "results": []}))
    result = await call_adapter(
        NhtsaAdapter(http),
        "recalls.by_vehicle",
        {"make": "toyota", "model": "corolla", "model_year": 2020},
    )
    await http.close()
    assert result.data["count"] == 0
    assert result.data["available"] == 0
    assert result.primitives == []


async def test_aviationweather_metar_builds_observations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["ids"] == "KSEA,KSFO"
        return httpx.Response(
            200,
            json=[
                {
                    "icaoId": "KSEA",
                    "name": "Seattle-Tacoma Intl, WA, US",
                    "rawOb": "METAR KSEA 121453Z 15005KT 10SM",
                    "temp": 2.2,
                    "dewp": 1.7,
                    "wdir": 150,
                    "wspd": 5,
                    "visib": "10+",
                    "altim": 1027.2,
                    "lat": 47.4447,
                    "lon": -122.3144,
                    "reportTime": "2026-12-12T15:00:00.000Z",
                }
            ],
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        AviationWeatherAdapter(http), "metar.current", {"stations": "KSEA,KSFO", "hours": 3}
    )
    await http.close()

    assert result.data["count"] == 1
    report = result.data["reports"][0]
    assert report["station"] == "KSEA"
    assert report["visibility"] == "10+"
    assert result.primitives[0].kind == "observation"
    assert result.primitives[0].metric == "metar"
    assert result.primitives[0].value.startswith("METAR KSEA")
    assert result.primitives[0].dimensions == {"station": "KSEA"}


async def test_aviationweather_rejects_oversized_station_lists(settings) -> None:
    with pytest.raises(ValidationError):
        MetarOptions(stations="KSEA,KSFO,KJFK,KLAX,KDEN,KORD,KDFW,KBOS,KEWR")


async def test_tfl_line_status_builds_events(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/Line/Mode/tube/Status"
        return httpx.Response(
            200,
            json=_one_status(
                [
                    {"id": "bakerloo", "name": "Bakerloo", "status": "Good Service"},
                    {"id": "central", "name": "Central", "status": "Severe Delays"},
                ]
            ),
        )

    http = gateway(settings, handler)
    result = await call_adapter(TflAdapter(http), "lines.status", {"mode": "tube"})
    await http.close()

    assert result.data["count"] == 2
    assert len(result.primitives) == 2
    assert result.primitives[0].name == "Bakerloo: Good Service"
    assert result.primitives[1].name == "Central: Severe Delays"
    assert result.primitives[0].start_at == datetime(2026, 12, 10, 15, tzinfo=UTC)


async def test_tfl_line_status_rejects_unknown_mode(settings) -> None:
    with pytest.raises(ValidationError):
        TflLineStatusOptions(mode="bus")


async def test_tfl_bikepoints_extract_dock_counts(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/BikePoint/Search":
            assert request.url.params["query"] == "hoxton"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "BikePoints_30",
                        "commonName": "Windsor Terrace, Hoxton",
                        "lat": 51.529154,
                        "lon": -0.093421,
                    }
                ],
            )
        assert request.url.path == "/BikePoint/BikePoints_30"
        return httpx.Response(
            200,
            json={
                "id": "BikePoints_30",
                "additionalProperties": [
                    {"key": "NbBikes", "value": "5"},
                    {"key": "NbEmptyDocks", "value": "10"},
                    {"key": "NbDocks", "value": "15"},
                ],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(TflAdapter(http), "bikepoints.search", {"query": "hoxton"})
    await http.close()

    point = result.data["bike_points"][0]
    assert point["bikes"] == 5
    assert point["empty_docks"] == 10
    assert point["docks"] == 15
    place = result.primitives[0]
    assert place.kind == "place"
    assert place.place_type == "bike_point"
    assert place.latitude == pytest.approx(51.529154)


async def test_mbta_vehicles_build_events_with_route_filter(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["filter[route]"] == "Red"
        assert request.url.params["page[limit]"] == "5"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "vehicle-1944",
                        "attributes": {
                            "label": "1944",
                            "latitude": 42.331,
                            "longitude": -71.109,
                            "bearing": 330.0,
                            "current_status": "INCOMING_AT",
                            "speed_km_h": 32.0,
                            "direction_id": 0,
                            "updated_at": "2026-12-12T15:00:03-05:00",
                        },
                    }
                ]
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        MbtaAdapter(http), "vehicles.by_route", {"route": "Red", "limit": 5}
    )
    await http.close()

    vehicle = result.data["vehicles"][0]
    assert vehicle["label"] == "1944"
    assert vehicle["status"] == "INCOMING_AT"
    assert result.data["count"] == 1
    event = result.primitives[0]
    assert event.kind == "event"
    assert event.name == "Vehicle 1944 on Red"
    assert event.location == "42.3310,-71.1090"
    assert event.start_at is not None


async def test_mbta_invalid_route_pattern_is_rejected(settings) -> None:
    with pytest.raises(ValidationError):
        MbtaVehicleOptions(route="Red!/x")


async def test_swiss_locations_map_coordinates(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["query"] == "zurich"
        assert request.url.params["limit"] == "2"
        return httpx.Response(
            200,
            json={
                "stations": [
                    {
                        "id": "8503000",
                        "name": "Zürich HB",
                        "coordinate": {"type": "WGS84", "x": 47.378176, "y": 8.540212},
                        "distance": None,
                        "icon": "train",
                    }
                ]
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        SwissTransportAdapter(http), "locations.search", {"query": "zurich", "limit": 2}
    )
    await http.close()

    station = result.data["stations"][0]
    assert station["latitude"] == pytest.approx(47.378176)
    assert station["longitude"] == pytest.approx(8.540212)
    place = result.primitives[0]
    assert place.kind == "place"
    assert place.name == "Zürich HB"
    assert place.place_type == "station"


async def test_citybikes_filters_networks_by_query_and_country(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "networks": [
                    {
                        "id": "frelo",
                        "name": "frelo",
                        "company": ["nextbike GmbH"],
                        "location": {
                            "latitude": 50.94,
                            "longitude": 6.96,
                            "city": "Cologne",
                            "country": "DE",
                        },
                    },
                    {
                        "id": "citibike",
                        "name": "Citi Bike",
                        "company": ["Citibike"],
                        "location": {
                            "latitude": 40.72,
                            "longitude": -74.0,
                            "city": "New York",
                            "country": "US",
                        },
                    },
                ]
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(CityBikesAdapter(http), "networks.search", {"query": "frelo"})
    assert result.data["count"] == 1
    network = result.data["networks"][0]
    assert network["id"] == "frelo"
    assert network["country"] == "DE"
    assert result.primitives[0].attributes["company"] == ["nextbike GmbH"]

    result = await call_adapter(
        CityBikesAdapter(http), "networks.search", {"query": "bike", "country": "US"}
    )
    assert result.data["count"] == 1
    assert result.data["networks"][0]["id"] == "citibike"

    result = await call_adapter(CityBikesAdapter(http), "networks.search", {"query": "harbor"})
    assert result.data["count"] == 0
    assert result.primitives == []
    assert result.data["networks"] == []
    await http.close()


async def test_adsb_point_builds_events_and_paths(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/point/52.5000/13.4000/10.0"
        return httpx.Response(
            200,
            json={
                "ac": [
                    {
                        "hex": "4bc84e",
                        "flight": "PGT5GX  ",
                        "r": "TC-RBN",
                        "t": "A21N",
                        "alt_baro": 38000,
                        "gs": 450.0,
                        "lat": 52.36,
                        "lon": 13.5,
                        "dst": 5.4,
                        "seen": 2.5,
                    },
                    {
                        "hex": "3c3d48",
                        "alt_baro": "ground",
                        "gs": 0.0,
                        "lat": 52.364331,
                        "lon": 13.495527,
                        "seen": 7.0,
                    },
                    {"hex": None},
                ]
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        AdsbLolAdapter(http),
        "aircraft.nearby",
        {"latitude": 52.5, "longitude": 13.4, "radius_nm": 10},

    )
    await http.close()

    assert result.data["count"] == 2
    airborne = result.data["aircraft"][0]
    assert airborne["altitude_ft"] == 38000
    assert airborne["on_ground"] is False
    assert airborne["callsign"] == "PGT5GX"
    grounded = result.data["aircraft"][1]
    assert grounded["on_ground"] is True
    assert grounded["altitude_ft"] is None
    event = result.primitives[0]
    assert event.name == "PGT5GX (A21N)"
    assert event.location == "52.3600,13.5000"
    assert event.start_at is not None


async def test_adsb_options_bounds_are_enforced() -> None:
    with pytest.raises(ValidationError):
        AdsbAircraftOptions(latitude=95.0, longitude=0.0)
    with pytest.raises(ValidationError):
        AdsbAircraftOptions(latitude=0.0, longitude=0.0, radius_nm=500.0)
    assert AdsbAircraftOptions(latitude=0.0, longitude=0.0).radius_nm == 10.0


async def test_all_option_models_forbid_extra_fields() -> None:
    models = (
        VinDecodeOptions,
        RecallOptions,
        MetarOptions,
        TflLineStatusOptions,
        TflBikePointsOptions,
        MbtaVehicleOptions,
        SwissLocationsOptions,
        CityBikesOptions,
        AdsbAircraftOptions,
    )
    for model in models:
        with pytest.raises(ValidationError):
            model.model_validate({"extra_field": "x"})


async def test_gateway_error_is_wrapped_as_upstream_error(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(503))
    with pytest.raises(UpstreamError):
        await call_adapter(TflAdapter(http), "lines.status", {"mode": "tube"})
    await http.close()


async def test_build_adapters_wires_the_transit_slice(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json={}))
    try:
        adapters = build_adapters(http)
        assert [adapter.provider_id for adapter in adapters] == [
            "nhtsa",
            "aviationweather",
            "tfl",
            "mbta",
            "swiss-transport",
            "citybikes",
            "adsb-lol",
        ]
        for adapter in adapters:
            capabilities = {capability.id for capability in adapter.descriptor.capabilities}
            assert capabilities == adapter.primitive_capabilities()
            assert adapter.descriptor.license
            assert adapter.descriptor.attribution
    finally:
        await http.close()


_CHANGED = [
    (NhtsaAdapter, "vehicles.decode_vin", {"vin": "1HGCM82633A004352"}, {"Results": [{"X": "1"}]}),
    (AviationWeatherAdapter, "metar.current", {"stations": "KSEA"}, {"metars": []}),
    (AviationWeatherAdapter, "metar.current", {"stations": "KSEA"}, [{"station": "KSEA"}]),
    (TflAdapter, "lines.status", {"mode": "tube"}, {"lines": []}),
    (TflAdapter, "lines.status", {"mode": "tube"}, [{"id": "a", "name": "A"}]),
    (TflAdapter, "bikepoints.search", {"query": "hyde"}, {"points": []}),
    (MbtaAdapter, "vehicles.by_route", {"route": "Red"}, {"vehicles": []}),
    (SwissTransportAdapter, "locations.search", {"query": "Bern"}, {"results": []}),
    (SwissTransportAdapter, "locations.search", {"query": "Bern"}, {"stations": [{"n": "Bern"}]}),
    (CityBikesAdapter, "networks.search", {"query": "paris"}, {"networks": []}),
    (CityBikesAdapter, "networks.search", {"query": "paris"}, {"items": []}),
    (AdsbLolAdapter, "aircraft.nearby", {"latitude": 1, "longitude": 1}, {"aircraft": []}),
    (AdsbLolAdapter, "aircraft.nearby", {"latitude": 1, "longitude": 1}, {"ac": [{"icao": "a"}]}),
]


@pytest.mark.parametrize(("adapter", "capability", "options", "body"), _CHANGED)
async def test_a_changed_answer_is_an_error(settings, adapter, capability, options, body) -> None:
    http = gateway(settings, lambda _: httpx.Response(200, json=body))
    with pytest.raises(UpstreamError):
        await call_adapter(adapter(http), capability, options)
    await http.close()


@pytest.mark.parametrize(
    ("adapter", "capability", "options", "reply", "key"),
    [
        (
            AviationWeatherAdapter,
            "metar.current",
            {"stations": "KSEA"},
            httpx.Response(204),
            "reports",
        ),
        (
            TflAdapter,
            "bikepoints.search",
            {"query": "hyde"},
            httpx.Response(200, json=[]),
            "bike_points",
        ),
        (
            MbtaAdapter,
            "vehicles.by_route",
            {"route": "Red"},
            httpx.Response(200, json={"data": []}),
            "vehicles",
        ),
        (
            SwissTransportAdapter,
            "locations.search",
            {"query": "zz"},
            httpx.Response(200, json={"stations": []}),
            "stations",
        ),
        (
            SwissTransportAdapter,
            "locations.search",
            {"query": "zz"},
            httpx.Response(200, json={"stations": [{"id": None, "name": "Zz Street 1"}]}),
            "stations",
        ),
        (
            AdsbLolAdapter,
            "aircraft.nearby",
            {"latitude": 1, "longitude": 1},
            httpx.Response(200, json={"ac": None, "total": 0}),
            "aircraft",
        ),
    ],
)
async def test_an_empty_answer_stays_empty(
    settings, adapter, capability, options, reply, key
) -> None:
    http = gateway(settings, lambda _: reply)
    result = await call_adapter(adapter(http), capability, options)
    await http.close()
    assert result.data["count"] == 0 and "note" not in result.data
    assert result.data[key] == []


async def test_recalls_without_a_list_need_a_zero_count(settings) -> None:
    options = {"make": "honda", "model": "accord", "model_year": 2020}
    http = gateway(settings, lambda _: httpx.Response(200, json={"Count": 3}))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(NhtsaAdapter(http), "recalls.by_vehicle", options)
    await http.close()


async def test_rows_that_cannot_be_read_are_counted(settings) -> None:
    rows = [{"id": "v1", "attributes": {"label": "1"}}, {"attributes": {}}]
    http = gateway(settings, lambda _: httpx.Response(200, json={"data": rows}))
    result = await call_adapter(MbtaAdapter(http), "vehicles.by_route", {"route": "Red"})
    await http.close()
    assert result.data["count"] == 1 and "1 of 2 rows" in result.data["note"]


async def test_tfl_says_when_dock_counts_could_not_be_read(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/BikePoint/Search":
            return httpx.Response(200, json=[{"id": "BikePoints_30", "commonName": "Hoxton"}])
        return httpx.Response(200, json={})

    http = gateway(settings, handler)
    result = await call_adapter(TflAdapter(http), "bikepoints.search", {"query": "hoxton"})
    await http.close()
    assert result.data["count"] == 1
    assert result.data["note"] == "The dock counts could not be read for this many points: 1."
