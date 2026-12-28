"""Transit, travel and vehicles: NHTSA, Aviation Weather, TfL, MBTA, Swiss Transport, adsb.lol."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_unread
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    number_value,
    parse_datetime,
    primitive_id,
    text_value,
)
from pergamon.primitives import Entity, Event, Observation, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_object, unread_note

NHTSA_VPIC_HOSTS = ("vpic.nhtsa.dot.gov",)
NHTSA_API_HOSTS = ("api.nhtsa.gov",)
AVWX_HOSTS = ("aviationweather.gov",)
TFL_HOSTS = ("api.tfl.gov.uk",)
MBTA_HOSTS = ("api-v3.mbta.com",)
SWISS_HOSTS = ("transport.opendata.ch",)
CITYBIKES_HOSTS = ("api.citybik.es",)
ADSB_HOSTS = ("api.adsb.lol",)


def _field(row: dict[str, JsonValue], *keys: str) -> str | None:
    for key in keys:
        value = text_value(row.get(key))
        if value is not None:
            return value
    return None


def _rows(
    value: JsonValue | None,
    source: str,
    readable: Callable[[dict[str, JsonValue]], bool],
    total: JsonValue | None = None,
) -> tuple[list[dict[str, JsonValue]], dict[str, JsonValue]]:
    """The rows that can be read, and a note on those that cannot.

    A missing list is empty only when the publisher counts zero.
    """
    listed = as_list(value)
    if listed is None and int_value(total) != 0:
        raise UpstreamError(
            f"{source} sent no list of results, so this is not evidence that nothing exists"
        )
    listed = listed or []
    rows = [row for row in map(as_dict, listed) if row is not None and readable(row)]
    note = unread_note(len(listed) - len(rows), len(listed), context=f"the {source} answer")
    return rows, note


class VinDecodeOptions(BaseModel, extra="forbid"):
    vin: str = Field(pattern=r"^[A-HJ-NPR-Z0-9]{11,17}$")


class RecallOptions(BaseModel, extra="forbid"):
    make: str = Field(min_length=2, max_length=40)
    model: str = Field(min_length=1, max_length=60)
    model_year: int = Field(ge=1950, le=2030)
    limit: int = Field(default=20, ge=1, le=100)


class MetarOptions(BaseModel, extra="forbid"):
    stations: str = Field(pattern=r"^[A-Z0-9]{3,4}(,[A-Z0-9]{3,4}){0,7}$")
    hours: int | None = Field(default=None, ge=1, le=6)


class TflLineStatusOptions(BaseModel, extra="forbid"):
    mode: Literal["tube", "overground", "dlr", "elizabeth-line", "tram"] = "tube"


class TflBikePointsOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=80)
    limit: int = Field(default=20, ge=1, le=100)


class MbtaVehicleOptions(BaseModel, extra="forbid"):
    route: str = Field(pattern=r"^[A-Za-z0-9._-]{1,16}$")
    limit: int = Field(default=20, ge=1, le=50)


class SwissLocationsOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=80)
    limit: int = Field(default=8, ge=1, le=15)


class CityBikesOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=60)
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    limit: int = Field(default=20, ge=1, le=50)


class AdsbAircraftOptions(BaseModel, extra="forbid"):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    radius_nm: float = Field(default=10.0, ge=1, le=50)
    limit: int = Field(default=50, ge=1, le=100)


class NhtsaAdapter(SourceAdapter):
    provider_id = "nhtsa"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NHTSA Vehicle Safety",
            description="Decode vehicle identification numbers and list safety recalls.",
            homepage="https://vpic.nhtsa.dot.gov",
            license="U.S. Government public domain data",
            attribution="National Highway Traffic Safety Administration (NHTSA)",
            capabilities=(
                CapabilityDescriptor(
                    id="vehicles.decode_vin",
                    summary="Decode a VIN into make, model, body class, engine and plant details.",
                    input_model=VinDecodeOptions,
                ),
                CapabilityDescriptor(
                    id="recalls.by_vehicle",
                    summary="Search NHTSA safety recalls by make, model and model year.",
                    input_model=RecallOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"vehicles.decode_vin", "recalls.by_vehicle"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "vehicles.decode_vin":
            return await self._decode(cast(VinDecodeOptions, options))
        if capability_id == "recalls.by_vehicle":
            return await self._recalls(cast(RecallOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _decode(self, options: VinDecodeOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{options.vin}",
            allowed_hosts=NHTSA_VPIC_HOSTS,
            params={"format": "json"},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="NHTSA decode response")
        rows = as_list(body.get("Results"))
        if not rows:
            raise UpstreamError("NHTSA decode response has no Results array")
        row = as_dict(rows[0]) or {}
        error = text_value(row.get("ErrorCode"))
        make = _field(row, "Make")
        model = _field(row, "Model")
        if not make and not model and error:
            raise ResourceNotFound(f"NHTSA has no decode data for VIN {options.vin}")
        if not make and not model:
            raise UpstreamError("NHTSA decode response has no make, model or error code")
        record: dict[str, JsonValue] = {
            "vin": options.vin,
            "make": make,
            "model": model,
            "model_year": _field(row, "ModelYear"),
            "manufacturer": _field(row, "ManufacturerName", "Manufacturer"),
            "trim": _field(row, "Trim"),
            "series": _field(row, "Series"),
            "body_class": _field(row, "BodyClass"),
            "vclass": _field(row, "VClass"),
            "engine_cylinders": int_value(row.get("EngineCylinders")),
            "engine_hp": number_value(row.get("EngineHP")),
            "fuel_type_primary": _field(row, "FuelTypePrimary"),
            "plant_country": _field(row, "PlantCountry"),
            "error_code": error,
            "url": f"https://vpic.nhtsa.dot.gov/decoder?VIN={options.vin}",
        }
        label = " ".join(
            part
            for part in (str(record["model_year"]), str(record["make"]), str(record["model"]))
            if part != "None"
        ).strip()
        primitive = Entity(
            id=primitive_id("nhtsa", "vehicle", options.vin),
            provider=self.provider_id,
            title=label or f"VIN {options.vin}",
            entity_type="vehicle",
            name=label or f"VIN {options.vin}",
            attributes=record,
        )
        return AdapterResult(
            data={"vin": options.vin, "vehicle": record},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=[primitive],
            attribution="National Highway Traffic Safety Administration (NHTSA)",
        )

    async def _recalls(self, options: RecallOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.nhtsa.gov/recalls/recallsByVehicle",
            allowed_hosts=NHTSA_API_HOSTS,
            params={
                "make": options.make,
                "model": options.model,
                "modelYear": options.model_year,
                "format": "json",
            },
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="NHTSA recalls response")
        rows, note = _rows(
            body.get("results"),
            "NHTSA",
            lambda row: bool(_field(row, "NHTSACampaignNumber", "Component")),
            body.get("Count"),
        )
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            campaign = text_value(row.get("NHTSACampaignNumber"))
            component = text_value(row.get("Component"))
            reported = text_value(row.get("ReportReceivedDate"))
            received = None
            if reported:
                try:
                    received = datetime.strptime(reported, "%m/%d/%Y").replace(tzinfo=UTC)
                except ValueError:
                    received = None
            summary = text_value(row.get("Summary"))
            record: dict[str, JsonValue] = {
                "campaign": campaign,
                "component": component,
                "manufacturer": text_value(row.get("Manufacturer")),
                "reported": reported,
                "summary": summary,
            }
            records.append(record)
            primitives.append(
                Event(
                    id=primitive_id("nhtsa", "recall", campaign, component),
                    provider=self.provider_id,
                    title=(
                        f"Recall {campaign}: {component}" if campaign else f"Recall: {component}"
                    ),
                    name=(
                        f"Recall {campaign}: {component}" if campaign else f"Recall: {component}"
                    ),
                    start_at=received,
                    organizer=text_value(row.get("Manufacturer")),
                    attributes=record,
                )
            )
            if len(records) >= options.limit:
                break
        return AdapterResult(
            data={
                "make": options.make,
                "model": options.model,
                "model_year": options.model_year,
                "recalls": records,
                "count": len(records),
                "available": int_value(body.get("Count")),
                **note,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution="National Highway Traffic Safety Administration (NHTSA)",
        )


class AviationWeatherAdapter(SourceAdapter):
    provider_id = "aviationweather"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NOAA Aviation Weather",
            description="Current METAR observations for airport weather stations.",
            homepage="https://aviationweather.gov",
            license="U.S. Government public domain data",
            attribution="NOAA Aviation Weather Center",
            capabilities=(
                CapabilityDescriptor(
                    id="metar.current",
                    summary="Fetch current METAR weather reports for up to eight airport stations.",
                    input_model=MetarOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"metar.current"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "metar.current":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        metar = cast(MetarOptions, options)
        params: dict[str, str | int | float | bool | None] = {
            "ids": metar.stations,
            "format": "json",
        }
        if metar.hours is not None:
            params["hours"] = metar.hours
        result = await self._http.get(
            "https://aviationweather.gov/api/data/metar",
            allowed_hosts=AVWX_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        # The service documents status 204, with no body, as a valid request without data.
        rows, note = _rows(
            [] if result.status_code == 204 else result.json(),
            "Aviation Weather Center",
            lambda row: bool(_field(row, "icaoId")),
        )
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            station = text_value(row.get("icaoId"))
            raw = text_value(row.get("rawOb"))
            record: dict[str, JsonValue] = {
                "station": station,
                "name": text_value(row.get("name")),
                "raw": raw,
                "temperature_c": number_value(row.get("temp")),
                "dewpoint_c": number_value(row.get("dewp")),
                "wind_direction_deg": number_value(row.get("wdir")),
                "wind_speed_kt": number_value(row.get("wspd")),
                "visibility": text_value(row.get("visib")),
                "altimeter_hpa": number_value(row.get("altim")),
                "latitude": number_value(row.get("lat")),
                "longitude": number_value(row.get("lon")),
                "report_time": text_value(row.get("reportTime")),
            }
            records.append(record)
            primitives.append(
                Observation(
                    id=primitive_id(
                        "aviationweather", "metar", station, text_value(row.get("reportTime"))
                    ),
                    provider=self.provider_id,
                    title=f"METAR {station}",
                    metric="metar",
                    value=raw,
                    observed_at=parse_datetime(row.get("reportTime")),
                    dimensions={"station": station},
                    attributes=record,
                )
            )
        return AdapterResult(
            data={"stations": metar.stations, "reports": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution="NOAA Aviation Weather Center",
        )


class TflAdapter(SourceAdapter):
    provider_id = "tfl"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Transport for London",
            description="Live TfL line status and docked bike hire points.",
            homepage="https://api.tfl.gov.uk",
            license="Transport for London open data; free keyless access subject to TfL API terms",
            attribution="Transport for London",
            capabilities=(
                CapabilityDescriptor(
                    id="lines.status",
                    summary="Read live status for a TfL network mode (tube, dlr, tram).",
                    input_model=TflLineStatusOptions,
                ),
                CapabilityDescriptor(
                    id="bikepoints.search",
                    summary="Search Santander Cycles bike hire docking points by name or location.",
                    input_model=TflBikePointsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"lines.status", "bikepoints.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "lines.status":
            return await self._line_status(cast(TflLineStatusOptions, options))
        if capability_id == "bikepoints.search":
            return await self._bike_points(cast(TflBikePointsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _line_status(self, options: TflLineStatusOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.tfl.gov.uk/Line/Mode/{options.mode}/Status",
            allowed_hosts=TFL_HOSTS,
        )
        ensure_success(result, provider=self.provider_id)
        rows, note = _rows(
            result.json(),
            "Transport for London",
            lambda row: bool(
                _field(row, "id")
                and _field(row, "name")
                and any(
                    _field(as_dict(status) or {}, "statusSeverityDescription")
                    for status in as_list(row.get("lineStatuses")) or []
                )
            ),
        )
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            line_id = text_value(row.get("id"))
            line_name = text_value(row.get("name"))
            statuses = as_list(row.get("lineStatuses")) or []
            for status_value in statuses:
                status = as_dict(status_value)
                if status is None:
                    continue
                severity = text_value(status.get("statusSeverityDescription"))
                if severity is None:
                    continue
                validity = as_list(status.get("validityPeriods"))
                start_at = None
                if validity:
                    first = as_dict(validity[0]) or {}
                    start_at = parse_datetime(first.get("fromDate"))
                record: dict[str, JsonValue] = {
                    "line_id": line_id,
                    "line": line_name,
                    "status": severity,
                    "severity": int_value(status.get("statusSeverity")),
                    "disruptions": len(as_list(row.get("disruptions")) or []),
                }
                records.append(record)
                primitives.append(
                    Event(
                        id=primitive_id("tfl", "line-status", line_id, str(record["severity"])),
                        provider=self.provider_id,
                        title=f"{line_name}: {severity}",
                        name=f"{line_name}: {severity}",
                        start_at=start_at,
                        attributes=record,
                    )
                )
        return AdapterResult(
            data={"mode": options.mode, "lines": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution="Transport for London",
        )

    async def _dock_counts(self, point_id: str) -> dict[str, JsonValue] | None:
        try:
            result = await self._http.get(
                f"https://api.tfl.gov.uk/BikePoint/{point_id}",
                allowed_hosts=TFL_HOSTS,
            )
            ensure_success(result, provider=self.provider_id)
            body = as_object(result.json(), context="TfL bike point detail")
        except UpstreamError:
            return None
        properties: dict[str, JsonValue] = {}
        for prop in as_list(body.get("additionalProperties")) or []:
            item = as_dict(prop)
            if item is None:
                continue
            key = text_value(item.get("key"))
            if key is None:
                continue
            count = int_value(item.get("value"))
            properties[key] = count if count is not None else item.get("value")
        return properties

    async def _bike_points(self, options: TflBikePointsOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.tfl.gov.uk/BikePoint/Search",
            allowed_hosts=TFL_HOSTS,
            params={"query": options.query},
        )
        ensure_success(result, provider=self.provider_id)
        rows, note = _rows(
            result.json(),
            "Transport for London",
            lambda row: bool(_field(row, "id") and _field(row, "commonName")),
        )
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows[: options.limit]:
            point_id = str(text_value(row.get("id")))
            name = str(text_value(row.get("commonName")))
            record: dict[str, JsonValue] = {
                "id": point_id,
                "name": name,
                "latitude": number_value(row.get("lat")),
                "longitude": number_value(row.get("lon")),
            }
            records.append(record)
            primitives.append(
                Place(
                    id=primitive_id("tfl", "bikepoint", point_id),
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    latitude=number_value(record["latitude"]),
                    longitude=number_value(record["longitude"]),
                    place_type="bike_point",
                    url=f"https://tfl.gov.uk/find/cycle-hire/{point_id.removeprefix('BikePoints_')}",
                    attributes=record,
                )
            )
        # Search results omit dock counts; enrich the bounded result set with detail lookups.
        unread = 0
        for record in records[:10]:
            detail = await self._dock_counts(str(record["id"]))
            if not detail or "NbDocks" not in detail:
                unread += 1
            if detail is None:
                continue
            record["bikes"] = detail.get("NbBikes")
            record["empty_docks"] = detail.get("NbEmptyDocks")
            record["docks"] = detail.get("NbDocks")
        if unread:
            note_unread()
            left = f"The dock counts could not be read for this many points: {unread}."
            note = {"note": " ".join(filter(None, (text_value(note.get("note")), left)))}
        return AdapterResult(
            data={"query": options.query, "bike_points": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution="Transport for London",
        )


class MbtaAdapter(SourceAdapter):
    provider_id = "mbta"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="MBTA",
            description="Live MBTA vehicles on Boston transit routes.",
            homepage="https://www.mbta.com/developer",
            license="Massachusetts Bay Transportation Authority open data; free keyless API tier",
            attribution="Massachusetts Bay Transportation Authority",
            capabilities=(
                CapabilityDescriptor(
                    id="vehicles.by_route",
                    summary="List live vehicles on an MBTA route with position and status.",
                    input_model=MbtaVehicleOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"vehicles.by_route"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "vehicles.by_route":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        mbta = cast(MbtaVehicleOptions, options)
        result = await self._http.get(
            "https://api-v3.mbta.com/vehicles",
            allowed_hosts=MBTA_HOSTS,
            params={"filter[route]": mbta.route, "page[limit]": mbta.limit},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="MBTA vehicles response")
        rows, note = _rows(body.get("data"), "MBTA", lambda row: bool(_field(row, "id")))
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            vehicle_id = text_value(row.get("id"))
            attributes = as_dict(row.get("attributes")) or {}
            label = text_value(attributes.get("label"))
            latitude = number_value(attributes.get("latitude"))
            longitude = number_value(attributes.get("longitude"))
            record: dict[str, JsonValue] = {
                "id": vehicle_id,
                "label": label,
                "route": mbta.route,
                "latitude": latitude,
                "longitude": longitude,
                "bearing": number_value(attributes.get("bearing")),
                "status": text_value(attributes.get("current_status")),
                "speed_kmh": number_value(attributes.get("speed_km_h")),
                "direction_id": int_value(attributes.get("direction_id")),
                "updated_at": text_value(attributes.get("updated_at")),
            }
            records.append(record)
            primitives.append(
                Event(
                    id=primitive_id("mbta", "vehicle", vehicle_id),
                    provider=self.provider_id,
                    title=f"Vehicle {label or vehicle_id} on {mbta.route}",
                    name=f"Vehicle {label or vehicle_id} on {mbta.route}",
                    start_at=parse_datetime(attributes.get("updated_at")),
                    location=(f"{latitude:.4f},{longitude:.4f}" if latitude is not None else None),
                    attributes=record,
                )
            )
        return AdapterResult(
            data={"route": mbta.route, "vehicles": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution="Massachusetts Bay Transportation Authority",
        )


class SwissTransportAdapter(SourceAdapter):
    provider_id = "swiss-transport"

    def __init__(self, http: HttpGateway, *, timeout_seconds: float | None = None) -> None:
        self._http = http
        self._timeout_seconds = timeout_seconds
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Swiss Transport OpenData",
            description="Search Swiss public transport stations by name.",
            homepage="https://transport.opendata.ch",
            license="Swiss transport open data; free keyless API tier",
            attribution="transport.opendata.ch (Swiss Transport Data)",
            capabilities=(
                CapabilityDescriptor(
                    id="locations.search",
                    summary="Search Swiss stations by name and read their coordinates.",
                    input_model=SwissLocationsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"locations.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "locations.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        swiss = cast(SwissLocationsOptions, options)
        result = await self._http.get(
            "https://transport.opendata.ch/v1/locations",
            allowed_hosts=SWISS_HOSTS,
            timeout_seconds=self._timeout_seconds,
            params={"query": swiss.query, "limit": swiss.limit},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Swiss locations response")
        rows, note = _rows(
            body.get("stations"),
            "transport.opendata.ch",
            lambda row: "id" in row and bool(_field(row, "name")),
        )
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            station_id = text_value(row.get("id"))
            name = str(text_value(row.get("name")))
            if station_id is None:
                continue  # An address or a sight. Only stations have an ID.
            coordinate = as_dict(row.get("coordinate")) or {}
            latitude = number_value(coordinate.get("x"))
            longitude = number_value(coordinate.get("y"))
            record: dict[str, JsonValue] = {
                "id": station_id,
                "name": name,
                "latitude": latitude,
                "longitude": longitude,
                "distance_m": number_value(row.get("distance")),
                "icon": text_value(row.get("icon")),
            }
            records.append(record)
            primitives.append(
                Place(
                    id=primitive_id("swiss-transport", "station", station_id),
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    latitude=latitude,
                    longitude=longitude,
                    place_type="station",
                    attributes=record,
                )
            )
        return AdapterResult(
            data={"query": swiss.query, "stations": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution="transport.opendata.ch (Swiss Transport Data)",
        )


class CityBikesAdapter(SourceAdapter):
    provider_id = "citybikes"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CityBikes",
            description="Index of bike-share networks worldwide with locations and operators.",
            homepage="https://api.citybik.es",
            license="CityBikes API terms (free, attribution required)",
            attribution="CityBikes (api.citybik.es) and individual bike-share operators",
            capabilities=(
                CapabilityDescriptor(
                    id="networks.search",
                    summary="Search bike-share networks by name, company, city or country code.",
                    input_model=CityBikesOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"networks.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "networks.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(CityBikesOptions, options)
        result = await self._http.get(
            "https://api.citybik.es/v2/networks",
            allowed_hosts=CITYBIKES_HOSTS,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="CityBikes response")
        rows, note = _rows(
            body.get("networks"),
            "CityBikes",
            lambda row: bool(
                _field(row, "id")
                and _field(row, "name")
                and _field(as_dict(row.get("location")) or {}, "country")
            ),
        )
        if not rows:
            raise UpstreamError(
                "CityBikes sent an empty list of all networks, so this is not evidence that "
                "nothing exists"
            )
        needle = search.query.lower()
        country = search.country.upper() if search.country else None
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            network_id = text_value(row.get("id"))
            name = str(text_value(row.get("name")))
            location = as_dict(row.get("location")) or {}
            city = text_value(location.get("city"))
            network_country = text_value(location.get("country"))
            companies: list[JsonValue] = [
                company
                for company in (as_list(row.get("company")) or [])
                if isinstance(company, str) and company.strip()
            ]
            if country and (network_country or "").upper() != country:
                continue
            company_text = " ".join(str(company) for company in companies)
            haystack = " ".join([name, city or "", network_country or "", company_text]).lower()
            if needle not in haystack:
                continue
            latitude = number_value(location.get("latitude"))
            longitude = number_value(location.get("longitude"))
            record: dict[str, JsonValue] = {
                "id": network_id,
                "name": name,
                "city": city,
                "country": network_country,
                "latitude": latitude,
                "longitude": longitude,
                "company": companies,
            }
            if len(records) >= search.limit:
                break
            records.append(record)
            primitives.append(
                Place(
                    id=primitive_id("citybikes", "network", network_id),
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    latitude=latitude,
                    longitude=longitude,
                    place_type="bike_share_network",
                    address=(f"{city}, {network_country}" if city else network_country),
                    attributes=record,
                )
            )
        return AdapterResult(
            data={"query": search.query, "networks": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            cache_ttl_seconds=3600,
            attribution="CityBikes (api.citybik.es) and individual bike-share operators",
        )


class AdsbLolAdapter(SourceAdapter):
    provider_id = "adsb-lol"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="adsb.lol",
            description="Open ADS-B feed of live aircraft positions near a point.",
            homepage="https://adsb.lol",
            license="adsb.lol open data terms (community ADS-B feeders)",
            attribution="adsb.lol community ADS-B feeders",
            capabilities=(
                CapabilityDescriptor(
                    id="aircraft.nearby",
                    summary="List live aircraft within a radius of coordinates with altitude.",
                    input_model=AdsbAircraftOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"aircraft.nearby"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "aircraft.nearby":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        adsb = cast(AdsbAircraftOptions, options)
        result = await self._http.get(
            f"https://api.adsb.lol/v2/point/{adsb.latitude:.4f}/{adsb.longitude:.4f}/{adsb.radius_nm:.1f}",
            allowed_hosts=ADSB_HOSTS,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="adsb.lol response")
        rows, note = _rows(
            body.get("ac"), "adsb.lol", lambda row: bool(_field(row, "hex")), body.get("total")
        )
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows[: adsb.limit]:
            hex_id = text_value(row.get("hex"))
            callsign = text_value(row.get("flight"))
            on_ground = row.get("alt_baro") == "ground"
            seen = number_value(row.get("seen"))
            latitude = number_value(row.get("lat"))
            longitude = number_value(row.get("lon"))
            record: dict[str, JsonValue] = {
                "hex": hex_id,
                "callsign": callsign,
                "registration": text_value(row.get("r")),
                "aircraft_type": text_value(row.get("t")),
                "altitude_ft": None if on_ground else number_value(row.get("alt_baro")),
                "on_ground": on_ground,
                "ground_speed_kts": number_value(row.get("gs")),
                "latitude": latitude,
                "longitude": longitude,
                "distance_nm": number_value(row.get("dst")),
                "seen_s": seen,
            }
            records.append(record)
            seen_at = (
                datetime.now(UTC) - timedelta(seconds=seen)
                if seen is not None and seen >= 0
                else None
            )
            primitives.append(
                Event(
                    id=primitive_id("adsb-lol", "aircraft", hex_id),
                    provider=self.provider_id,
                    title=(f"{callsign} ({row.get('t')})" if callsign else f"Aircraft {hex_id}"),
                    name=(f"{callsign} ({row.get('t')})" if callsign else f"Aircraft {hex_id}"),
                    start_at=seen_at,
                    location=(f"{latitude:.4f},{longitude:.4f}" if latitude is not None else None),
                    attributes=record,
                )
            )
        return AdapterResult(
            data={
                "latitude": adsb.latitude,
                "longitude": adsb.longitude,
                "radius_nm": adsb.radius_nm,
                "aircraft": records,
                "count": len(records),
                **note,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=primitives,
            attribution="adsb.lol community ADS-B feeders",
        )


def build_adapters(
    http: HttpGateway, *, swiss_timeout: float | None = None
) -> list[SourceAdapter]:
    return [
        NhtsaAdapter(http),
        AviationWeatherAdapter(http),
        TflAdapter(http),
        MbtaAdapter(http),
        SwissTransportAdapter(http, timeout_seconds=swiss_timeout),
        CityBikesAdapter(http),
        AdsbLolAdapter(http),
    ]
