"""U.S. Census TIGERweb State and County boundaries by GEOID."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import (
    ResourceNotFound,
    UpstreamError,
    UpstreamRejected,
    UpstreamResponseTooLarge,
)
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    number_value,
    primitive_id,
    text_value,
)
from pergamon.primitives import Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_object

CENSUS_BOUNDARY_HOSTS = ("tigerweb.geo.census.gov",)
SERVICE_URL = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb/State_County/MapServer"
HOMEPAGE = "https://www.census.gov/data/developers/data-sets/TIGERweb-map-service.html"
_VINTAGE = re.compile(r"([A-Z][a-z]+ \d{1,2}, \d{4}) vintage")

_DEFAULT_DECIMALS = 6
_COORDINATE_REFERENCE = "EPSG:4326 (WGS 84, [longitude, latitude] in decimal degrees)"

_CAVEATS = (
    "Census statistical geography as published in the TIGERweb State_County service for the "
    "vintage named in dataset.vintage_note. It is not a legal boundary determination, a survey "
    "or legal advice, and a GEOID missing from this vintage does not mean the area never existed.",
    "Geometry is the shape TIGERweb serves for display and analysis. Vertex counts are modest "
    "and it was not compared with TIGER/Line shapefiles, so do not treat it as survey-grade.",
    "Coordinates are rounded to geometry_request.coordinate_decimals decimal degrees "
    "(6 is about 0.11 m, 3 about 111 m). Simplification, when requested, removes vertices "
    "within geometry_request.simplify_degrees decimal degrees and can remove small parts.",
)


@dataclass(frozen=True)
class _Layer:
    layer_id: int
    level: Literal["state", "county"]
    name: str
    mtfcc: str


_STATE = _Layer(0, "state", "States", "G4000")
_COUNTY = _Layer(1, "county", "Counties", "G4020")


class BoundariesGetOptions(BaseModel, extra="forbid"):
    geoid: str = Field(
        pattern=r"^(?:[0-9]{2}|[0-9]{5})$",
        description=(
            "Census GEOID as text with leading zeros: 2 digits for a state (11 is the District "
            "of Columbia, 36 is New York) or 5 digits for a county (36061 is New York County)."
        ),
    )
    include_geometry: bool = Field(
        default=True,
        description="Return the GeoJSON shape. Set false for codes and areas only.",
    )
    coordinate_decimals: int = Field(
        default=_DEFAULT_DECIMALS,
        ge=3,
        le=6,
        description=(
            "Decimal places kept in each longitude and latitude, in degrees. "
            "6 is about 0.11 m, 5 about 1.1 m, 4 about 11 m and 3 about 111 m."
        ),
    )
    simplify_degrees: float = Field(
        default=0,
        ge=0,
        le=0.1,
        allow_inf_nan=False,
        description=(
            "Remove vertices closer than this distance, in decimal degrees (0.001 is about "
            "111 m of latitude). 0 returns every vertex TIGERweb serves."
        ),
    )

    @model_validator(mode="after")
    def _geometry_settings_need_geometry(self) -> BoundariesGetOptions:
        if not self.include_geometry and (
            self.coordinate_decimals != _DEFAULT_DECIMALS or self.simplify_degrees != 0
        ):
            raise ValueError("coordinate_decimals and simplify_degrees apply only to geometry")
        return self


class CensusBoundariesAdapter(SourceAdapter):
    provider_id = "census-boundaries"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="U.S. Census TIGERweb boundaries",
            description=(
                "State and county names, codes, land and water areas and the GeoJSON shape "
                "for a Census GEOID, from the Census Bureau TIGERweb State_County service."
            ),
            homepage=HOMEPAGE,
            license=(
                "U.S. Census Bureau data (U.S. federal government work); "
                "see Census Bureau website policies and terms of service"
            ),
            attribution="Source: U.S. Census Bureau, TIGERweb",
            capabilities=(
                CapabilityDescriptor(
                    id="boundaries.get",
                    summary=(
                        "Get a U.S. state (2-digit GEOID) or county (5-digit GEOID) with its "
                        "codes, areas and GeoJSON boundary."
                    ),
                    input_model=BoundariesGetOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"boundaries.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "boundaries.get":
            return await self._get(cast(BoundariesGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _get(self, options: BoundariesGetOptions) -> AdapterResult:
        layer = _STATE if len(options.geoid) == 2 else _COUNTY
        layer_url = f"{SERVICE_URL}/{layer.layer_id}"

        metadata_result = await self._http.get(
            layer_url, allowed_hosts=CENSUS_BOUNDARY_HOSTS, params={"f": "json"}
        )
        ensure_success(metadata_result, provider=self.provider_id)
        metadata = _validate_layer(metadata_result.json(), layer)

        params: dict[str, str | int | float | bool | None] = {
            "where": f"GEOID='{options.geoid}'",
            "outFields": "*",
            "returnGeometry": options.include_geometry,
            "outSR": 4326,
            "f": "geojson",
        }
        if options.include_geometry:
            params["geometryPrecision"] = options.coordinate_decimals
            if options.simplify_degrees > 0:
                params["maxAllowableOffset"] = options.simplify_degrees
        try:
            result = await self._http.get(
                f"{layer_url}/query", allowed_hosts=CENSUS_BOUNDARY_HOSTS, params=params
            )
        except UpstreamResponseTooLarge as exc:
            raise UpstreamResponseTooLarge(
                f"The {layer.level} boundary for {options.geoid} exceeds the gateway size limit. "
                "Retry with a larger simplify_degrees such as 0.001 or a smaller "
                "coordinate_decimals.",
                upstream_status=exc.upstream_status,
            ) from exc
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="TIGERweb query response")
        _raise_for_service_error(body)

        features = as_list(body.get("features"))
        if features is None:
            raise UpstreamError("TIGERweb query response has no features array")
        if not features:
            raise ResourceNotFound(
                f"No {layer.level} with GEOID {options.geoid} in TIGERweb "
                f"({metadata['vintage_note'] or 'current vintage'}). Retired or renumbered "
                "areas are not in the current vintage."
            )
        if len(features) != 1:
            raise UpstreamError(f"TIGERweb returned {len(features)} features for one GEOID")

        feature = as_object(features[0], context="TIGERweb feature")
        properties = as_object(feature.get("properties"), context="TIGERweb properties")
        record = _record(properties, layer, options.geoid)
        geometry: dict[str, JsonValue] | None = None
        geometry_summary: dict[str, JsonValue] | None = None
        caveats = list(_CAVEATS)
        if options.include_geometry:
            geometry = _validate_geometry(
                feature.get("geometry"),
                internal_point=(
                    cast(float, record["internal_point_latitude"]),
                    cast(float, record["internal_point_longitude"]),
                ),
                tolerance=options.simplify_degrees + 0.00001,
            )
            geometry_summary = _summarize(geometry)
            if cast(float, geometry_summary["bbox_width_degrees"]) > 180:
                caveats.append(
                    "Parts of this area lie on both sides of longitude 180/-180, so its bounding "
                    "box spans nearly every longitude. Use the polygons, not the box."
                )

        data: dict[str, JsonValue] = {
            **record,
            "geometry_type": text_value(geometry.get("type")) if geometry else None,
            "geometry": cast(JsonValue, geometry),
            "geometry_summary": cast(JsonValue, geometry_summary),
            "geometry_request": {
                "included": options.include_geometry,
                "coordinate_reference": _COORDINATE_REFERENCE if options.include_geometry else None,
                "coordinate_decimals": options.coordinate_decimals
                if options.include_geometry
                else None,
                "simplify_degrees": options.simplify_degrees if options.include_geometry else None,
                "simplified": options.simplify_degrees > 0,
            },
            "dataset": {
                "service": "TIGERweb/State_County MapServer",
                "layer_id": layer.layer_id,
                "layer_name": layer.name,
                "vintage_note": metadata["vintage_note"],
                "vintage_date": metadata["vintage_date"],
                "source_text": metadata["copyright"],
                "retrieved_from": layer_url,
            },
            "download_url": result.url,
            "caveats": cast(JsonValue, caveats),
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url, metadata_result.url],
            upstream_status=result.status_code,
            primitives=[_place(record, data, result.url)],
            cache_ttl_seconds=86_400,
        )


def _raise_for_service_error(body: dict[str, JsonValue]) -> None:
    """ArcGIS reports query failures as HTTP 200 with an error object."""
    error = as_dict(body.get("error"))
    if error is None:
        return
    code = int_value(error.get("code"))
    message = text_value(error.get("message")) or "query failed"
    failure = UpstreamRejected if code is not None and 400 <= code < 500 else UpstreamError
    raise failure(f"TIGERweb rejected the request: {message}", upstream_status=code)


def _validate_layer(payload: JsonValue, layer: _Layer) -> dict[str, str | None]:
    body = as_object(payload, context="TIGERweb layer metadata")
    _raise_for_service_error(body)
    fields = {
        text_value(item.get("name"))
        for item in (as_dict(field) for field in as_list(body.get("fields")) or [])
        if item is not None
    }
    if (
        text_value(body.get("name")) != layer.name
        or text_value(body.get("geometryType")) != "esriGeometryPolygon"
        or not {"GEOID", "NAME", "MTFCC", "STATE"} <= fields
    ):
        raise UpstreamError(
            f"TIGERweb layer {layer.layer_id} is no longer the {layer.name} polygon layer"
        )
    description = text_value(body.get("description"))
    match = _VINTAGE.search(description or "")
    return {
        "vintage_note": description,
        "vintage_date": match.group(1) if match else None,
        "copyright": text_value(body.get("copyrightText")),
    }


def _coordinate(value: JsonValue | None, limit: float) -> float:
    number = number_value(value)
    if number is None or not math.isfinite(number) or abs(number) > limit:
        raise UpstreamError("TIGERweb returned an invalid internal point")
    return number


def _record(
    properties: dict[str, JsonValue], layer: _Layer, requested: str
) -> dict[str, JsonValue]:
    geoid = text_value(properties.get("GEOID"))
    state = text_value(properties.get("STATE"))
    county = text_value(properties.get("COUNTY"))
    name = text_value(properties.get("NAME"))
    if geoid != requested:
        raise UpstreamError(f"TIGERweb returned GEOID {geoid} for requested GEOID {requested}")
    if state != requested[:2] or text_value(properties.get("MTFCC")) != layer.mtfcc:
        raise UpstreamError(f"TIGERweb returned a record that is not the {layer.level} {geoid}")
    if layer.level == "county" and county != requested[2:]:
        raise UpstreamError(f"TIGERweb county code {county} does not match GEOID {geoid}")
    if name is None:
        raise UpstreamError(f"TIGERweb returned no name for GEOID {geoid}")
    ns_key = "STATENS" if layer.level == "state" else "COUNTYNS"
    return {
        "geoid": geoid,
        "level": layer.level,
        "name": name,
        "basename": text_value(properties.get("BASENAME")),
        "state_fips": state,
        "county_fips": county if layer.level == "county" else None,
        "state_abbreviation": text_value(properties.get("STUSAB")),
        "gnis_id": text_value(properties.get(ns_key)),
        "mtfcc": text_value(properties.get("MTFCC")),
        "legal_statistical_area_code": text_value(properties.get("LSADC")),
        "functional_status": text_value(properties.get("FUNCSTAT")),
        "county_class_code": text_value(properties.get("COUNTYCC")),
        "census_region": text_value(properties.get("REGION")),
        "census_division": text_value(properties.get("DIVISION")),
        "land_area_square_meters": int_value(properties.get("AREALAND")),
        "water_area_square_meters": int_value(properties.get("AREAWATER")),
        "internal_point_latitude": _coordinate(properties.get("INTPTLAT"), 90),
        "internal_point_longitude": _coordinate(properties.get("INTPTLON"), 180),
    }


def _ring_ok(ring: JsonValue) -> list[list[float]] | None:
    positions = as_list(ring)
    if positions is None or len(positions) < 4:
        return None
    clean: list[list[float]] = []
    for position in positions:
        pair = as_list(position)
        if pair is None or len(pair) < 2:
            return None
        longitude, latitude = number_value(pair[0]), number_value(pair[1])
        if (
            longitude is None
            or latitude is None
            or not math.isfinite(longitude)
            or not math.isfinite(latitude)
            or abs(longitude) > 180
            or abs(latitude) > 90
        ):
            return None
        clean.append([longitude, latitude])
    return clean if clean[0] == clean[-1] else None


def _polygons(geometry: dict[str, JsonValue]) -> list[list[list[list[float]]]]:
    kind = text_value(geometry.get("type"))
    coordinates = as_list(geometry.get("coordinates"))
    if kind not in {"Polygon", "MultiPolygon"} or not coordinates:
        raise UpstreamError("TIGERweb returned no Polygon or MultiPolygon geometry")
    raw_polygons = coordinates if kind == "MultiPolygon" else [cast(JsonValue, coordinates)]
    polygons: list[list[list[list[float]]]] = []
    for raw_polygon in raw_polygons:
        raw_rings = as_list(raw_polygon)
        if not raw_rings:
            raise UpstreamError("TIGERweb returned an empty polygon")
        rings = [_ring_ok(raw_ring) for raw_ring in raw_rings]
        if any(ring is None for ring in rings):
            raise UpstreamError("TIGERweb returned a malformed polygon ring")
        polygons.append([ring for ring in rings if ring is not None])
    return polygons


def _validate_geometry(
    value: JsonValue | None, *, internal_point: tuple[float, float], tolerance: float
) -> dict[str, JsonValue]:
    geometry = as_dict(value)
    if geometry is None:
        raise UpstreamError("TIGERweb returned no geometry for a requested boundary")
    polygons = _polygons(geometry)
    longitudes = [p[0] for polygon in polygons for ring in polygon for p in ring]
    latitudes = [p[1] for polygon in polygons for ring in polygon for p in ring]
    latitude, longitude = internal_point
    if not (
        min(longitudes) - tolerance <= longitude <= max(longitudes) + tolerance
        and min(latitudes) - tolerance <= latitude <= max(latitudes) + tolerance
    ):
        raise UpstreamError("TIGERweb geometry does not contain the record's internal point")
    return geometry


def _summarize(geometry: dict[str, JsonValue]) -> dict[str, JsonValue]:
    polygons = _polygons(geometry)
    positions = [p for polygon in polygons for ring in polygon for p in ring]
    west, east = min(p[0] for p in positions), max(p[0] for p in positions)
    south, north = min(p[1] for p in positions), max(p[1] for p in positions)
    return {
        "polygon_count": len(polygons),
        "ring_count": sum(len(polygon) for polygon in polygons),
        "position_count": len(positions),
        "bbox": [west, south, east, north],
        "bbox_width_degrees": east - west,
    }


def _place(record: dict[str, JsonValue], data: dict[str, JsonValue], url: str) -> Primitive:
    geoid = str(record["geoid"])
    level = str(record["level"])
    dataset = cast(dict[str, JsonValue], data["dataset"])
    identifiers = {"geoid": geoid, "state_fips": str(record["state_fips"])}
    for key in ("county_fips", "gnis_id", "state_abbreviation"):
        if record.get(key):
            identifiers[key] = str(record[key])
    attributes: dict[str, JsonValue] = {
        key: record[key]
        for key in (
            "land_area_square_meters",
            "water_area_square_meters",
            "functional_status",
            "legal_statistical_area_code",
            "mtfcc",
        )
    }
    attributes["geometry_type"] = data["geometry_type"]
    attributes["geometry_summary"] = data["geometry_summary"]
    attributes["geometry_request"] = data["geometry_request"]
    attributes["vintage_note"] = dataset["vintage_note"]
    return Place(
        id=primitive_id("census-boundaries", geoid),
        provider="census-boundaries",
        title=str(record["name"]),
        name=str(record["name"]),
        summary=f"U.S. {level} boundary, GEOID {geoid}. {dataset['vintage_note'] or ''}".strip(),
        latitude=cast(float, record["internal_point_latitude"]),
        longitude=cast(float, record["internal_point_longitude"]),
        place_type=level,
        url=url,
        identifiers=identifiers,
        attributes=attributes,
    )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [CensusBoundariesAdapter(http)]
