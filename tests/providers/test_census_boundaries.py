from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import (
    ResourceNotFound,
    UpstreamError,
    UpstreamRejected,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway
from pergamon.providers.census_boundaries import (
    BoundariesGetOptions,
    CensusBoundariesAdapter,
    build_adapters,
)

SERVICE = "/arcgis/rest/services/TIGERweb/State_County/MapServer"
STATE_VINTAGE = "States (or statistically equivalent entities); January 1, 2026 vintage"
COUNTY_VINTAGE = "Counties (or statistically equivalent entities); January 1, 2026 vintage"


def _ring(west: float, south: float, east: float, north: float) -> list[list[float]]:
    return [[west, south], [west, north], [east, north], [east, south], [west, south]]


def _layer(name: str, description: str, extra_fields: tuple[str, ...]) -> dict[str, Any]:
    names = ("MTFCC", "GEOID", "STATE", "NAME", *extra_fields)
    return {
        "type": "Feature Layer",
        "name": name,
        "description": description,
        "copyrightText": "Source: U.S. Census Bureau",
        "geometryType": "esriGeometryPolygon",
        "fields": [{"name": field, "type": "esriFieldTypeString"} for field in names],
    }


STATE_LAYER = _layer("States", STATE_VINTAGE, ("STUSAB", "STATENS"))
COUNTY_LAYER = _layer("Counties", COUNTY_VINTAGE, ("COUNTY", "COUNTYNS"))

DC_FEATURE: dict[str, Any] = {
    "type": "Feature",
    "geometry": {"type": "Polygon", "coordinates": [_ring(-77.12, 38.79, -76.91, 38.99)]},
    "properties": {
        "MTFCC": "G4000",
        "GEOID": "11",
        "STATE": "11",
        "STATENS": "01702382",
        "BASENAME": "District of Columbia",
        "NAME": "District of Columbia",
        "LSADC": "00",
        "FUNCSTAT": "A",
        "AREALAND": 158319362,
        "AREAWATER": 18706618,
        "REGION": "3",
        "DIVISION": "5",
        "STUSAB": "DC",
        "CENTLAT": "+38.9047586",
        "CENTLON": "-077.0162860",
        "INTPTLAT": "+38.9041000",
        "INTPTLON": "-077.0172342",
    },
}

NEW_YORK_COUNTY_FEATURE: dict[str, Any] = {
    "type": "Feature",
    "geometry": {
        "type": "MultiPolygon",
        "coordinates": [
            [_ring(-74.05, 40.68, -73.91, 40.88)],
            [_ring(-74.04, 40.69, -74.03, 40.70)],
        ],
    },
    "properties": {
        "MTFCC": "G4020",
        "GEOID": "36061",
        "STATE": "36",
        "COUNTY": "061",
        "COUNTYNS": "00974129",
        "BASENAME": "New York",
        "NAME": "New York County",
        "LSADC": "06",
        "FUNCSTAT": "C",
        "COUNTYCC": "H6",
        "AREALAND": 58683896,
        "AREAWATER": 28997859,
        "INTPTLAT": "+40.7765730",
        "INTPTLON": "-073.9702623",
    },
}

LOS_ANGELES_COUNTY_PROPERTIES = {
    "MTFCC": "G4020",
    "GEOID": "06037",
    "STATE": "06",
    "COUNTY": "037",
    "COUNTYNS": "00277283",
    "BASENAME": "Los Angeles",
    "NAME": "Los Angeles County",
    "INTPTLAT": "+34.1963983",
    "INTPTLON": "-118.2618616",
}


def _collection(*features: dict[str, Any]) -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": list(features)}


def _gateway(
    settings: Settings,
    features: dict[str, Any] | Callable[[httpx.Request], httpx.Response],
    seen: list[httpx.Request] | None = None,
) -> HttpGateway:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "tigerweb.geo.census.gov"
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith("/query"):
            if callable(features):
                return features(request)
            return httpx.Response(200, json=features)
        layer = STATE_LAYER if request.url.path.endswith("/0") else COUNTY_LAYER
        return httpx.Response(200, json=layer)

    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def _query(request: httpx.Request) -> dict[str, str]:
    return {key: values[0] for key, values in parse_qs(urlsplit(str(request.url)).query).items()}


async def _run(
    settings: Settings, options: dict[str, object], features: dict[str, Any]
) -> tuple[Any, list[httpx.Request]]:
    seen: list[httpx.Request] = []
    http = _gateway(settings, features, seen)
    try:
        result = await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", options)
    finally:
        await http.close()
    return result, seen


async def test_state_with_leading_zero_free_code_returns_full_record(settings) -> None:
    result, seen = await _run(settings, {"geoid": "11"}, _collection(DC_FEATURE))

    assert [request.url.path for request in seen] == [f"{SERVICE}/0", f"{SERVICE}/0/query"]
    assert _query(seen[0]) == {"f": "json"}
    assert _query(seen[1]) == {
        "where": "GEOID='11'",
        "outFields": "*",
        "returnGeometry": "true",
        "outSR": "4326",
        "f": "geojson",
        "geometryPrecision": "6",
    }
    data = result.data
    assert data["geoid"] == "11"
    assert data["level"] == "state"
    assert data["name"] == "District of Columbia"
    assert data["state_abbreviation"] == "DC"
    assert data["gnis_id"] == "01702382"
    assert data["land_area_square_meters"] == 158319362
    assert data["water_area_square_meters"] == 18706618
    assert data["internal_point_latitude"] == 38.9041
    assert data["internal_point_longitude"] == -77.0172342
    assert data["geometry_type"] == "Polygon"
    assert data["geometry"] == DC_FEATURE["geometry"]
    assert data["geometry_summary"]["position_count"] == 5
    assert data["geometry_summary"]["bbox"] == [-77.12, 38.79, -76.91, 38.99]
    assert data["geometry_request"]["coordinate_decimals"] == 6
    assert data["geometry_request"]["simplified"] is False
    assert data["dataset"]["layer_name"] == "States"
    assert data["dataset"]["vintage_date"] == "January 1, 2026"
    assert data["dataset"]["vintage_note"] == STATE_VINTAGE
    assert data["dataset"]["source_text"] == "Source: U.S. Census Bureau"
    assert data["download_url"] == result.source_urls[0]
    assert "returnGeometry=true" in data["download_url"]
    assert result.source_urls[1].endswith(f"{SERVICE}/0?f=json")
    assert any("not a legal boundary determination" in caveat for caveat in data["caveats"])
    place = result.primitives[0]
    assert (place.kind, place.id, place.title) == (
        "place",
        "census-boundaries:11",
        "District of Columbia",
    )
    assert place.identifiers["geoid"] == "11"
    assert place.place_type == "state"
    assert place.latitude == 38.9041
    assert "geometry" not in place.attributes


async def test_county_keeps_leading_zero_codes_and_every_polygon(settings) -> None:
    result, seen = await _run(settings, {"geoid": "36061"}, _collection(NEW_YORK_COUNTY_FEATURE))

    assert seen[0].url.path == f"{SERVICE}/1"
    assert _query(seen[1])["where"] == "GEOID='36061'"
    data = result.data
    assert (data["level"], data["state_fips"], data["county_fips"]) == ("county", "36", "061")
    assert data["name"] == "New York County"
    assert data["basename"] == "New York"
    assert data["gnis_id"] == "00974129"
    assert data["county_class_code"] == "H6"
    assert data["geometry_type"] == "MultiPolygon"
    assert data["geometry"]["coordinates"] == NEW_YORK_COUNTY_FEATURE["geometry"]["coordinates"]
    assert data["geometry_summary"]["polygon_count"] == 2
    assert data["dataset"]["layer_name"] == "Counties"
    assert result.primitives[0].identifiers["county_fips"] == "061"
    assert result.cache_ttl_seconds == 86_400


async def test_county_with_leading_zero_state_code(settings) -> None:
    feature = copy.deepcopy(NEW_YORK_COUNTY_FEATURE)
    feature["properties"] = LOS_ANGELES_COUNTY_PROPERTIES
    feature["geometry"] = {
        "type": "Polygon",
        "coordinates": [_ring(-118.95, 32.8, -117.65, 34.82)],
    }
    result, seen = await _run(settings, {"geoid": "06037"}, _collection(feature))

    assert _query(seen[1])["where"] == "GEOID='06037'"
    assert (result.data["geoid"], result.data["state_fips"], result.data["county_fips"]) == (
        "06037",
        "06",
        "037",
    )


async def test_simplification_and_precision_are_sent_and_reported(settings) -> None:
    result, seen = await _run(
        settings,
        {"geoid": "11", "simplify_degrees": 0.001, "coordinate_decimals": 5},
        _collection(DC_FEATURE),
    )

    assert _query(seen[1])["maxAllowableOffset"] == "0.001"
    assert _query(seen[1])["geometryPrecision"] == "5"
    request = result.data["geometry_request"]
    assert request["simplified"] is True
    assert request["simplify_degrees"] == 0.001
    assert request["coordinate_decimals"] == 5
    assert "EPSG:4326" in request["coordinate_reference"]


async def test_geometry_can_be_declined_explicitly(settings) -> None:
    feature = copy.deepcopy(DC_FEATURE)
    feature["geometry"] = None
    result, seen = await _run(
        settings, {"geoid": "11", "include_geometry": False}, _collection(feature)
    )

    assert _query(seen[1])["returnGeometry"] == "false"
    assert "geometryPrecision" not in _query(seen[1])
    assert result.data["geometry"] is None
    assert result.data["geometry_request"]["included"] is False
    assert result.data["geoid"] == "11"


async def test_alaska_style_area_across_the_antimeridian_is_flagged(settings) -> None:
    feature = copy.deepcopy(DC_FEATURE)
    feature["properties"].update(GEOID="02", STATE="02", NAME="Alaska", INTPTLON="-152.78")
    feature["properties"]["INTPTLAT"] = "+63.33"
    feature["geometry"] = {
        "type": "MultiPolygon",
        "coordinates": [
            [_ring(-179.2, 51.2, -130.0, 71.4)],
            [_ring(179.5, 51.2, 179.86, 51.9)],
        ],
    }
    result, _ = await _run(settings, {"geoid": "02"}, _collection(feature))

    assert result.data["geometry_summary"]["bbox_width_degrees"] > 300
    assert "both sides of longitude 180" in result.data["caveats"][-1]


@pytest.mark.parametrize(
    "options",
    [
        {"geoid": "6"},
        {"geoid": "123"},
        {"geoid": "123456"},
        {"geoid": "ab"},
        {"geoid": "３６"},
        {"geoid": "36061 "},
        {"geoid": "36\n"},
        {"geoid": 36},
        {"geoid": ""},
        {},
        {"geoid": "36", "url": "https://example.com"},
        {"geoid": "36", "coordinate_decimals": 2},
        {"geoid": "36", "coordinate_decimals": 7},
        {"geoid": "36", "simplify_degrees": -0.1},
        {"geoid": "36", "simplify_degrees": 0.2},
        {"geoid": "36", "simplify_degrees": float("nan")},
        {"geoid": "36", "include_geometry": False, "simplify_degrees": 0.01},
        {"geoid": "36", "include_geometry": False, "coordinate_decimals": 4},
    ],
)
def test_invalid_options_are_rejected(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        BoundariesGetOptions.model_validate(options)


async def test_unknown_geoid_is_not_found_and_names_the_vintage(settings) -> None:
    http = _gateway(settings, _collection())
    with pytest.raises(ResourceNotFound, match="09001.*January 1, 2026 vintage"):
        await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", {"geoid": "09001"})
    await http.close()


def _mutated(**changes: object) -> dict[str, Any]:
    feature = copy.deepcopy(NEW_YORK_COUNTY_FEATURE)
    feature["properties"].update(changes)
    return _collection(feature)


@pytest.mark.parametrize(
    "payload",
    [
        _mutated(GEOID="36059"),
        _mutated(STATE="34"),
        _mutated(COUNTY="059"),
        _mutated(MTFCC="G4000"),
        _mutated(NAME=" "),
        _mutated(INTPTLAT="+95.0"),
        _mutated(INTPTLAT="not-a-number"),
        _collection(NEW_YORK_COUNTY_FEATURE, NEW_YORK_COUNTY_FEATURE),
        {"type": "FeatureCollection"},
        {"type": "FeatureCollection", "features": [{"type": "Feature", "properties": None}]},
    ],
)
async def test_identity_mismatch_is_an_upstream_error(settings, payload: dict[str, Any]) -> None:
    http = _gateway(settings, payload)
    with pytest.raises(UpstreamError):
        await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", {"geoid": "36061"})
    await http.close()


def _with_geometry(geometry: object) -> dict[str, Any]:
    feature = copy.deepcopy(NEW_YORK_COUNTY_FEATURE)
    feature["geometry"] = geometry
    return _collection(feature)


@pytest.mark.parametrize(
    "geometry",
    [
        None,
        {"type": "Point", "coordinates": [-73.97, 40.77]},
        {"type": "Polygon", "coordinates": []},
        {"type": "Polygon", "coordinates": [[[-74, 40], [-74, 41], [-73, 41]]]},
        {"type": "Polygon", "coordinates": [[[-74, 40], [-74, 41], [-73, 41], [-73, 40]]]},
        {"type": "Polygon", "coordinates": [_ring(-74.05, 40.68, 193.0, 40.88)]},
        {"type": "Polygon", "coordinates": [_ring(-80.0, 40.0, -79.0, 41.0)]},
        {"type": "MultiPolygon", "coordinates": [[]]},
    ],
)
async def test_requested_shape_is_never_silently_dropped(settings, geometry: object) -> None:
    http = _gateway(settings, _with_geometry(geometry))
    with pytest.raises(UpstreamError):
        await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", {"geoid": "36061"})
    await http.close()


async def test_service_error_inside_a_200_response_is_rejected(settings) -> None:
    http = _gateway(settings, {"error": {"code": 400, "message": "Failed to execute query."}})
    with pytest.raises(UpstreamRejected, match="Failed to execute query"):
        await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", {"geoid": "36061"})
    await http.close()


async def test_upstream_http_error_is_not_not_found(settings) -> None:
    http = _gateway(settings, lambda _: httpx.Response(500, text="down"))
    with pytest.raises(UpstreamError) as caught:
        await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", {"geoid": "36061"})
    await http.close()
    assert not isinstance(caught.value, ResourceNotFound)
    assert caught.value.upstream_status == 500


async def test_renumbered_layer_is_detected_before_querying(settings) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json={**COUNTY_LAYER, "name": "Census Tracts"})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(UpstreamError, match="no longer the Counties polygon layer"):
        await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", {"geoid": "36061"})
    await http.close()
    assert seen == [f"{SERVICE}/1"]


async def test_oversized_boundary_explains_how_to_reduce_it() -> None:
    settings = Settings(
        env="development",
        min_host_interval_seconds=0,
        request_timeout_seconds=2,
        max_response_bytes=64_000,
    )
    http = _gateway(settings, lambda _: httpx.Response(200, content=b"x" * 70_000))
    with pytest.raises(UpstreamResponseTooLarge, match="simplify_degrees"):
        await call_adapter(CensusBoundariesAdapter(http), "boundaries.get", {"geoid": "48"})
    await http.close()


async def test_requests_stay_on_the_census_host(settings) -> None:
    result, seen = await _run(settings, {"geoid": "11"}, _collection(DC_FEATURE))

    assert {request.url.host for request in seen} == {"tigerweb.geo.census.gov"}
    assert all(request.method == "GET" for request in seen)
    assert all(url.startswith("https://tigerweb.geo.census.gov/") for url in result.source_urls)


def test_descriptor_declares_terms_and_one_operation() -> None:
    http = HttpGateway(Settings(env="development"), resolve_dns=False)
    adapter = build_adapters(http)[0]

    assert isinstance(adapter, CensusBoundariesAdapter)
    assert adapter.provider_id == "census-boundaries"
    assert [capability.id for capability in adapter.descriptor.capabilities] == ["boundaries.get"]
    assert adapter.primitive_capabilities() == {"boundaries.get"}
    assert adapter.descriptor.license and "Census" in adapter.descriptor.license
    assert adapter.descriptor.attribution == "Source: U.S. Census Bureau, TIGERweb"
    assert adapter.descriptor.homepage.startswith("https://www.census.gov/")
