"""Geography and environment: Photon, Zippopotam.us, NASA EONET, NOAA CO-OPS, USGS Water."""

from __future__ import annotations

import math
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    number_value,
    parse_datetime,
    primitive_id,
    stable_id,
    text_value,
)
from pergamon.primitives import Entity, Event, Observation, Place, Primitive
from pergamon.providers.base import EmptyOptions, SourceAdapter
from pergamon.providers.utils import as_object, named_rows, unread_note

PHOTON_HOSTS = ("photon.komoot.io",)
ZIPPOPOTAM_HOSTS = ("api.zippopotam.us",)
EONET_HOSTS = ("eonet.gsfc.nasa.gov",)
COOPS_HOSTS = ("api.tidesandcurrents.noaa.gov",)
WATERDATA_HOSTS = ("api.waterdata.usgs.gov",)

_OSM_PATH = {"N": "node", "W": "way", "R": "relation"}
_OSM_URL = "https://www.openstreetmap.org"


def _coordinate(payload: JsonValue | None, index: int) -> float | None:
    values = as_list(payload)
    if values is None or index >= len(values):
        return None
    return number_value(values[index])


def _date_text(day: date) -> str:
    return day.strftime("%Y%m%d")


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius = 6371.0088
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = phi2 - phi1
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * radius * math.asin(min(1.0, math.sqrt(a)))


class PhotonSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=5, ge=1, le=50)
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$")
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)

    @model_validator(mode="after")
    def _paired_bias(self) -> PhotonSearchOptions:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be provided together")
        return self


class PhotonReverseOptions(BaseModel, extra="forbid"):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    limit: int = Field(default=1, ge=1, le=20)
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,3}$")


class PhotonAdapter(SourceAdapter):
    provider_id = "photon"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Photon (OpenStreetMap)",
            description="Place search and reverse geocoding over OpenStreetMap via Photon.",
            homepage="https://photon.komoot.io",
            license="OpenStreetMap ODbL data; Photon public API fair-use terms",
            attribution="OpenStreetMap contributors / komoot Photon",
            capabilities=(
                CapabilityDescriptor(
                    id="places.search",
                    summary="Search OpenStreetMap places by free-text query.",
                    input_model=PhotonSearchOptions,
                ),
                CapabilityDescriptor(
                    id="places.reverse",
                    summary="Reverse geocode latitude and longitude to a city or address.",
                    input_model=PhotonReverseOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"places.search", "places.reverse"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "places.search":
            return await self._search(cast(PhotonSearchOptions, options))
        if capability_id == "places.reverse":
            return await self._reverse(cast(PhotonReverseOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: PhotonSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "q": options.query,
            "limit": options.limit,
        }
        if options.latitude is not None and options.longitude is not None:
            params["lat"] = options.latitude
            params["lon"] = options.longitude
        if options.language:
            params["lang"] = options.language
        result = await self._http.get(
            "https://photon.komoot.io/api/", allowed_hosts=PHOTON_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        return self._result(result.json(), result.url, result.status_code, query=options.query)

    async def _reverse(self, options: PhotonReverseOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "lat": options.latitude,
            "lon": options.longitude,
            "limit": options.limit,
        }
        if options.language:
            params["lang"] = options.language
        result = await self._http.get(
            "https://photon.komoot.io/reverse", allowed_hosts=PHOTON_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        return self._result(
            result.json(),
            result.url,
            result.status_code,
            query=f"{options.latitude},{options.longitude}",
        )

    def _result(self, payload: JsonValue, url: str, status: int, *, query: str) -> AdapterResult:
        body = as_object(payload, context="Photon response")
        features = as_list(body.get("features"))
        if features is None:
            raise UpstreamError("Photon response has no features array")
        records, note = named_rows(
            [record for record in map(_photon_record, features) if record is not None],
            len(features),
            "name",
            "osm_id",
            context="Photon",
        )
        return AdapterResult(
            data={"query": query, "places": records, "count": len(records), **note},
            source_urls=[url],
            upstream_status=status,
            primitives=_photon_primitives(records),
            attribution="OpenStreetMap contributors / komoot Photon",
        )


def _photon_record(feature: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(feature)
    if item is None:
        return None
    properties = as_dict(item.get("properties")) or {}
    geometry = as_dict(item.get("geometry")) or {}
    osm_type = text_value(properties.get("osm_type"))
    osm_id = int_value(properties.get("osm_id"))
    path = _OSM_PATH.get(osm_type or "", "node")
    name = (
        text_value(properties.get("name"))
        or text_value(properties.get("street"))
        or text_value(properties.get("city"))
        or text_value(properties.get("postcode"))
    )
    parts = [
        text_value(properties.get("street")),
        text_value(properties.get("housenumber")),
        text_value(properties.get("postcode")),
        text_value(properties.get("city")),
        text_value(properties.get("state")),
        text_value(properties.get("country")),
    ]
    return {
        "name": name,
        "place_type": text_value(properties.get("type")) or text_value(properties.get("osm_value")),
        "osm_type": osm_type,
        "osm_id": osm_id,
        "osm_url": f"{_OSM_URL}/{path}/{osm_id}" if osm_id is not None else None,
        "latitude": _coordinate(geometry.get("coordinates"), 1),
        "longitude": _coordinate(geometry.get("coordinates"), 0),
        "street": text_value(properties.get("street")),
        "house_number": text_value(properties.get("housenumber")),
        "postcode": text_value(properties.get("postcode")),
        "city": text_value(properties.get("city")),
        "district": text_value(properties.get("district")),
        "state": text_value(properties.get("state")),
        "country": text_value(properties.get("country")),
        "country_code": text_value(properties.get("countrycode")),
        "address": ", ".join(part for part in parts if part) or None,
    }


def _photon_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        osm_type = record.get("osm_type")
        osm_id = record.get("osm_id")
        reference = f"osm/{_OSM_PATH.get(str(osm_type), 'node')}/{osm_id}"
        address = record.get("address")
        name = record.get("name")
        primitives.append(
            Place(
                id=primitive_id("photon", reference),
                provider="photon",
                title=str(name or address or reference),
                name=str(name or address or reference),
                latitude=number_value(record.get("latitude")),
                longitude=number_value(record.get("longitude")),
                address=str(address) if address else None,
                place_type=str(record["place_type"]) if record.get("place_type") else None,
                url=str(record["osm_url"]) if record.get("osm_url") else None,
                identifiers={
                    key: str(value)
                    for key, value in record.items()
                    if key in {"osm_type", "osm_id"} and value is not None
                },
                attributes=dict(record),
            )
        )
    return primitives


class PostalLookupOptions(BaseModel, extra="forbid"):
    country: str = Field(min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$")
    postal_code: str = Field(min_length=1, max_length=12, pattern=r"^[A-Za-z0-9][A-Za-z0-9 -]*$")


class CityPostalOptions(BaseModel, extra="forbid"):
    country: str = Field(min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$")
    state: str = Field(min_length=1, max_length=40, pattern=r"^[A-Za-z0-9][A-Za-z0-9 .-]*$")
    city: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9 .'-]*$")


class ZippopotamAdapter(SourceAdapter):
    provider_id = "zippopotam"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Zippopotam.us",
            description="Look up places for a postal code, or postal codes for a city.",
            homepage="https://www.zippopotam.us",
            license="Postal data adapted from GeoNames (CC BY 4.0); Zippopotam.us free API",
            attribution="Zippopotam.us / GeoNames",
            capabilities=(
                CapabilityDescriptor(
                    id="postal.lookup",
                    summary="Look up places by ZIP code or postal code and country.",
                    input_model=PostalLookupOptions,
                ),
                CapabilityDescriptor(
                    id="city.postal_codes",
                    summary="List postal codes for a city within a country and state.",
                    input_model=CityPostalOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"postal.lookup", "city.postal_codes"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "postal.lookup":
            return await self._postal(cast(PostalLookupOptions, options))
        if capability_id == "city.postal_codes":
            return await self._city(cast(CityPostalOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _fetch(self, path: str, not_found: str) -> tuple[dict[str, JsonValue], str]:
        result = await self._http.get(
            f"https://api.zippopotam.us{path}", allowed_hosts=ZIPPOPOTAM_HOSTS
        )
        if result.status_code == 404:
            raise ResourceNotFound(not_found)
        ensure_success(result, provider=self.provider_id)
        return as_object(result.json(), context="Zippopotam response"), result.url

    async def _postal(self, options: PostalLookupOptions) -> AdapterResult:
        country = options.country.lower()
        body, url = await self._fetch(
            f"/{country}/{quote(options.postal_code, safe='')}",
            f"No places found for {options.country.upper()} {options.postal_code}",
        )
        places = as_list(body.get("places"))
        if places is None:
            raise UpstreamError("Zippopotam response has no places array")
        records: list[dict[str, JsonValue]] = [
            {
                "place_name": text_value(place.get("place name")),
                "state": text_value(place.get("state")),
                "state_code": text_value(place.get("state abbreviation")),
                "postal_code": text_value(place.get("post code"))
                or text_value(body.get("post code")),
                "latitude": number_value(place.get("latitude")),
                "longitude": number_value(place.get("longitude")),
                "url": url,
            }
            for place in (as_dict(place) or {} for place in places)
        ]
        records, note = named_rows(records, len(places), "place_name", context="Zippopotam")
        data: dict[str, JsonValue] = {
            "country": text_value(body.get("country")),
            "country_code": text_value(body.get("country abbreviation")),
            "postal_code": text_value(body.get("post code")),
            "places": cast(JsonValue, records),
            "count": len(records),
            **note,
        }
        return AdapterResult(
            data=data,
            source_urls=[url],
            primitives=_postal_primitives(records, str(data["country_code"] or country)),
            attribution="Zippopotam.us / GeoNames",
        )

    async def _city(self, options: CityPostalOptions) -> AdapterResult:
        country = options.country.lower()
        path = f"/{country}/{quote(options.state, safe='')}/{quote(options.city, safe='')}"
        body, url = await self._fetch(
            path, f"No postal codes found for {options.city}, {options.state} ({country})"
        )
        places = as_list(body.get("places"))
        if places is None:
            raise UpstreamError("Zippopotam response has no places array")
        records: list[dict[str, JsonValue]] = [
            {
                "place_name": text_value(place.get("place name")),
                "state": text_value(place.get("state")) or text_value(body.get("state")),
                "state_code": text_value(place.get("state abbreviation"))
                or text_value(body.get("state abbreviation")),
                "postal_code": text_value(place.get("post code")),
                "latitude": number_value(place.get("latitude")),
                "longitude": number_value(place.get("longitude")),
                "url": url,
            }
            for place in (as_dict(place) or {} for place in places)
        ]
        records, note = named_rows(records, len(places), "postal_code", context="Zippopotam")
        return AdapterResult(
            data={
                "country": text_value(body.get("country")),
                "country_code": text_value(body.get("country abbreviation")),
                "state": text_value(body.get("state")),
                "city": text_value(body.get("place name")),
                "postal_codes": cast(JsonValue, records),
                "count": len(records),
                **note,
            },
            source_urls=[url],
            primitives=_postal_primitives(records, str(options.country.upper())),
            attribution="Zippopotam.us / GeoNames",
        )


def _postal_primitives(records: list[dict[str, JsonValue]], country: str) -> list[Primitive]:
    # A postal code can cover several localities. Preserve unambiguous legacy keys.
    bases = [
        primitive_id("zippopotam", country, r.get("postal_code") or r.get("place_name"))
        for r in records
    ]
    counts = Counter(bases)
    keys = [
        stable_id(base, [r.get("place_name"), r.get("state_code"), r.get("state")])
        if counts[base] > 1
        else base
        for base, r in zip(bases, records, strict=True)
    ]
    localities = Counter(keys)
    primitives: list[Primitive] = []
    for key, record in zip(keys, records, strict=True):
        postal_code = record.get("postal_code")
        place_name = record.get("place_name")
        state = record.get("state")
        if postal_code is None and place_name is None:
            continue
        title = ", ".join(
            str(part) for part in (place_name, state, postal_code, country) if part is not None
        )
        if localities[key] > 1:
            key = stable_id(key, [record.get("latitude"), record.get("longitude")])
        primitives.append(
            Place(
                id=key,
                provider="zippopotam",
                title=title,
                name=str(place_name or postal_code),
                latitude=number_value(record.get("latitude")),
                longitude=number_value(record.get("longitude")),
                address=title,
                place_type="postal_code",
                url=str(record["url"]) if record.get("url") else None,
                identifiers={
                    key: str(value)
                    for key, value in record.items()
                    if key in {"postal_code", "state_code"} and value is not None
                },
                attributes=dict(record),
            )
        )
    return primitives


class EonetEventsOptions(BaseModel, extra="forbid"):
    category: str | None = Field(default=None, pattern=r"^[A-Za-z]{3,30}$")
    status: Literal["open", "closed", "all"] = "open"
    days: int | None = Field(default=None, ge=1, le=365)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    limit: int = Field(default=10, ge=1, le=100)

    @model_validator(mode="after")
    def _bbox_order(self) -> EonetEventsOptions:
        if self.bbox is not None:
            west, south, east, north = self.bbox
            if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
                raise ValueError("bbox must be west,south,east,north within valid ranges")
        return self


class EonetAdapter(SourceAdapter):
    provider_id = "eonet"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NASA EONET",
            description="Track natural events such as wildfires, storms, volcanoes and floods.",
            homepage="https://eonet.gsfc.nasa.gov",
            license="NASA Earth Observatory public data; NASA data are not copyrighted",
            attribution="NASA Earth Observatory Natural Event Tracker",
            capabilities=(
                CapabilityDescriptor(
                    id="events.list",
                    summary="List natural events filtered by category, status, days, and bbox.",
                    input_model=EonetEventsOptions,
                ),
                CapabilityDescriptor(
                    id="categories.list",
                    summary="List the natural event categories EONET tracks.",
                    input_model=EmptyOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"events.list", "categories.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "events.list":
            return await self._events(cast(EonetEventsOptions, options))
        if capability_id == "categories.list":
            return await self._categories()
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _events(self, options: EonetEventsOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "status": options.status,
            "limit": options.limit,
        }
        if options.category:
            params["category"] = options.category
        if options.days is not None:
            params["days"] = options.days
        if options.bbox is not None:
            params["bbox"] = ",".join(f"{value:g}" for value in options.bbox)
        result = await self._http.get(
            "https://eonet.gsfc.nasa.gov/api/v3/events", allowed_hosts=EONET_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="EONET response")
        events = as_list(body.get("events"))
        if events is None:
            raise UpstreamError("EONET response has no events array")
        records, note = named_rows(
            [record for record in map(_eonet_event, events) if record is not None],
            len(events),
            "id",
            "title",
            context="EONET",
        )
        return AdapterResult(
            data={
                "filters": {
                    "category": options.category,
                    "status": options.status,
                    "days": options.days,
                    "bbox": options.bbox,
                },
                "events": records,
                "count": len(records),
                **note,
            },
            source_urls=[result.url],
            primitives=_eonet_primitives(records),
            attribution="NASA Earth Observatory Natural Event Tracker",
        )

    async def _categories(self) -> AdapterResult:
        result = await self._http.get(
            "https://eonet.gsfc.nasa.gov/api/v3/categories", allowed_hosts=EONET_HOSTS
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="EONET categories")
        categories = as_list(body.get("categories"))
        if categories is None:
            raise UpstreamError("EONET response has no categories array")
        records = [
            {
                "id": text_value(category.get("id")),
                "title": text_value(category.get("title")),
                "description": text_value(category.get("description")),
                "url": text_value(category.get("link")),
            }
            for category in (as_dict(category) or {} for category in categories)
            if category.get("id") or category.get("title")
        ]
        return AdapterResult(
            data={
                "categories": records,
                "count": len(records),
                **unread_note(len(categories) - len(records), len(categories), context="EONET"),
            },
            primitives=[
                Entity(
                    id=primitive_id(self.provider_id, "category", r["id"] or r["title"]),
                    provider=self.provider_id,
                    name=str(r["title"] or r["id"]),
                    title=str(r["title"] or r["id"]),
                    entity_type="event category",
                    summary=r["description"],
                    url=r["url"] or result.url,
                    identifiers={"category": r["id"]} if r["id"] else {},
                )
                for r in records
            ],
            source_urls=[result.url],
            attribution="NASA Earth Observatory Natural Event Tracker",
        )


def _eonet_event(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None:
        return None
    sources = as_list(item.get("sources")) or []
    categories = as_list(item.get("categories")) or []
    geometry = as_list(item.get("geometry")) or []
    source_records: list[dict[str, JsonValue]] = [
        {"id": text_value(source.get("id")), "url": text_value(source.get("url"))}
        for source in (as_dict(source) or {} for source in sources)
    ]
    geometry_records: list[dict[str, JsonValue]] = [
        {
            "date": text_value(point.get("date")),
            "type": text_value(point.get("type")),
            "coordinates": as_list(point.get("coordinates")),
            "magnitude_value": number_value(point.get("magnitudeValue")),
            "magnitude_unit": text_value(point.get("magnitudeUnit")),
        }
        for point in (as_dict(point) or {} for point in geometry)
    ]
    latest: dict[str, JsonValue] | None = geometry_records[-1] if geometry_records else None
    source_url = next((entry["url"] for entry in source_records if entry["url"]), None)
    record: dict[str, JsonValue] = {
        "id": text_value(item.get("id")),
        "title": text_value(item.get("title")),
        "description": text_value(item.get("description")),
        "closed": text_value(item.get("closed")),
        "categories": [
            {"id": text_value(category.get("id")), "title": text_value(category.get("title"))}
            for category in (as_dict(category) or {} for category in categories)
        ],
        "sources": cast(JsonValue, source_records),
        "geometry": cast(JsonValue, geometry_records),
        "latest_geometry": latest,
        "url": str(source_url) if source_url else text_value(item.get("link")),
        "api_url": text_value(item.get("link")),
    }
    return record


def _eonet_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        latest = as_dict(record.get("latest_geometry")) or {}
        coordinates = as_list(latest.get("coordinates"))
        latitude = number_value(coordinates[1]) if coordinates and len(coordinates) > 1 else None
        longitude = number_value(coordinates[0]) if coordinates else None
        categories = as_list(record.get("categories")) or []
        labels = [
            str(category["id"])
            for category in (as_dict(category) or {} for category in categories)
            if category.get("id")
        ]
        primitives.append(
            Event(
                id=primitive_id("eonet", record.get("id")),
                provider="eonet",
                title=str(record.get("title") or record.get("id")),
                name=str(record.get("title") or record.get("id")),
                summary=text_value(record.get("description")),
                url=text_value(record.get("url")),
                labels=labels,
                start_at=parse_datetime(latest.get("date")),
                end_at=parse_datetime(record.get("closed")),
                identifiers={"eonet_id": str(record["id"])} if record.get("id") else {},
                attributes={
                    "latitude": latitude,
                    "longitude": longitude,
                    "magnitude_value": latest.get("magnitude_value"),
                    "magnitude_unit": latest.get("magnitude_unit"),
                    "categories": [label for label in labels],
                    "sources": record.get("sources"),
                },
            )
        )
    return primitives


class CoopsStationsOptions(BaseModel, extra="forbid"):
    station_type: Literal["waterlevels", "met", "currents", "tidepredictions", "harcon", "ofs"] = (
        "waterlevels"
    )
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    radius_km: int = Field(default=150, ge=1, le=2000)
    name_contains: str | None = Field(default=None, min_length=2, max_length=60)
    limit: int = Field(default=25, ge=1, le=200)

    @model_validator(mode="after")
    def _paired_center(self) -> CoopsStationsOptions:
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be provided together")
        return self


class CoopsWaterLevelOptions(BaseModel, extra="forbid"):
    station: str = Field(pattern=r"^\d{6,8}$")
    product: Literal[
        "water_level",
        "air_temperature",
        "water_temperature",
        "air_pressure",
        "wind",
        "conductivity",
        "salinity",
    ] = "water_level"
    datum: Literal["MLLW", "MSL", "MTL", "NAVD", "STND"] | None = "MLLW"
    units: Literal["metric", "english"] = "metric"
    time_zone: Literal["gmt", "lst", "lst_ldt"] = "gmt"
    begin_date: date | None = None
    end_date: date | None = None
    limit: int = Field(default=96, ge=1, le=500)

    @model_validator(mode="after")
    def _bounded_window(self) -> CoopsWaterLevelOptions:
        if (self.begin_date is None) != (self.end_date is None):
            raise ValueError("begin_date and end_date must be provided together")
        if self.begin_date is not None and self.end_date is not None:
            if self.end_date < self.begin_date:
                raise ValueError("end_date must not be before begin_date")
            if (self.end_date - self.begin_date).days > 30:
                raise ValueError("date window must be 30 days or less")
        return self


_COOPS_UNITS = {
    "water_level": {"metric": "m", "english": "ft"},
    "air_temperature": {"metric": "celsius", "english": "fahrenheit"},
    "water_temperature": {"metric": "celsius", "english": "fahrenheit"},
    "air_pressure": {"metric": "millibar", "english": "millibar"},
    "wind": {"metric": "m/s", "english": "mph"},
    "conductivity": {"metric": "mS/cm", "english": "mS/cm"},
    "salinity": {"metric": "psu", "english": "psu"},
}


class NoaaCoopsAdapter(SourceAdapter):
    provider_id = "noaa-coops"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NOAA CO-OPS",
            description="Find NOAA tide and weather stations and read their water observations.",
            homepage="https://tidesandcurrents.noaa.gov",
            license="U.S. Government public domain data; NOAA CO-OPS terms apply",
            attribution="NOAA Center for Operational Oceanographic Products and Services",
            capabilities=(
                CapabilityDescriptor(
                    id="stations.list",
                    summary="Find coastal water level and tide stations by distance or name.",
                    input_model=CoopsStationsOptions,
                ),
                CapabilityDescriptor(
                    id="water_level.observations",
                    summary="Read recent station observations (water level, temperature, wind).",
                    input_model=CoopsWaterLevelOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"stations.list", "water_level.observations"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "stations.list":
            return await self._stations(cast(CoopsStationsOptions, options))
        if capability_id == "water_level.observations":
            return await self._observations(cast(CoopsWaterLevelOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _stations(self, options: CoopsStationsOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations.json",
            allowed_hosts=COOPS_HOSTS,
            params={"type": options.station_type},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="CO-OPS stations")
        stations = as_list(body.get("stations"))
        if stations is None:
            raise UpstreamError("CO-OPS response has no stations array")
        records: list[dict[str, JsonValue]] = []
        skipped = 0
        for value in stations:
            station = as_dict(value)
            if station is None:
                skipped += 1
                continue
            station_id = text_value(station.get("id"))
            name = text_value(station.get("name"))
            latitude = number_value(station.get("lat"))
            longitude = number_value(station.get("lng"))
            if station_id is None or name is None:
                skipped += 1
                continue
            if options.name_contains and options.name_contains.lower() not in name.lower():
                continue
            distance = None
            if (
                options.latitude is not None
                and options.longitude is not None
                and latitude is not None
                and longitude is not None
            ):
                distance = _haversine_km(options.latitude, options.longitude, latitude, longitude)
                if distance > options.radius_km:
                    continue
            records.append(
                {
                    "id": station_id,
                    "name": name,
                    "latitude": latitude,
                    "longitude": longitude,
                    "state": text_value(station.get("state")),
                    "affiliations": text_value(station.get("affiliations")),
                    "tidal": station.get("tidal") is True,
                    "timezone": text_value(station.get("timezone")),
                    "distance_km": round(distance, 1) if distance is not None else None,
                    "url": f"https://tidesandcurrents.noaa.gov/stationhome.html?id={station_id}",
                }
            )
        if options.latitude is not None:
            records.sort(key=lambda record: number_value(record["distance_km"]) or 0.0)
        records = records[: options.limit]
        return AdapterResult(
            data={
                "station_type": options.station_type,
                "stations": records,
                "count": len(records),
                **unread_note(skipped, len(stations), context="the station list"),
            },
            source_urls=[result.url],
            primitives=[
                Place(
                    id=primitive_id("noaa-coops", record["id"]),
                    provider="noaa-coops",
                    title=str(record["name"]),
                    name=str(record["name"]),
                    latitude=number_value(record["latitude"]),
                    longitude=number_value(record["longitude"]),
                    address=str(record["state"]) if record["state"] else None,
                    place_type=f"coops_{options.station_type}_station",
                    url=str(record["url"]),
                    identifiers={"coops_station": str(record["id"])},
                    attributes=dict(record),
                )
                for record in records
            ],
            attribution="NOAA CO-OPS",
        )

    async def _observations(self, options: CoopsWaterLevelOptions) -> AdapterResult:
        today = datetime.now(UTC).date()
        begin = options.begin_date or (today - timedelta(days=1))
        end = options.end_date or today
        params: dict[str, str | int | float | bool | None] = {
            "product": options.product,
            "application": "pergamon",
            "station": options.station,
            "begin_date": _date_text(begin),
            "end_date": _date_text(end),
            "units": options.units,
            "time_zone": options.time_zone,
            "format": "json",
        }
        if options.product == "water_level" and options.datum:
            params["datum"] = options.datum
        result = await self._http.get(
            "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter",
            allowed_hosts=COOPS_HOSTS,
            params=params,
        )
        if result.status_code == 400:
            raise ResourceNotFound(
                f"NOAA CO-OPS rejected station {options.station} for {options.product}"
            )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="CO-OPS datagetter")
        rows = as_list(body.get("data"))
        if rows is None:
            error = as_dict(body.get("error"))
            message = text_value((error or {}).get("message")) or "no data array"
            if message.startswith("No data was found"):
                raise ResourceNotFound(f"NOAA CO-OPS: {message}")
            raise UpstreamError(f"NOAA CO-OPS returned no observations: {message}")
        metadata = as_dict(body.get("metadata")) or {}
        records, note = named_rows(
            [record for record in map(_coops_row, rows) if record is not None],
            len(rows),
            "time",
            context="the station readings",
        )
        available = len(records)
        records = records[: options.limit]
        station: dict[str, JsonValue] = {
            "id": text_value(metadata.get("id")) or options.station,
            "name": text_value(metadata.get("name")),
            "latitude": number_value(metadata.get("lat")),
            "longitude": number_value(metadata.get("lon")),
        }
        return AdapterResult(
            data={
                "station": station,
                "product": options.product,
                "unit": _COOPS_UNITS[options.product][options.units],
                "datum": options.datum if options.product == "water_level" else None,
                "time_zone": options.time_zone,
                "begin_date": begin.isoformat(),
                "end_date": end.isoformat(),
                "observations": records,
                "count": len(records),
                "available": available,
                "truncated": available > len(records),
                **note,
            },
            source_urls=[result.url],
            primitives=_coops_observations(
                records,
                station=station,
                product=options.product,
                unit=_COOPS_UNITS[options.product][options.units],
                time_zone=options.time_zone,
            ),
            attribution="NOAA CO-OPS",
        )


def _coops_row(value: JsonValue) -> dict[str, JsonValue] | None:
    row = as_dict(value)
    if row is None:
        return None
    return {
        "time": text_value(row.get("t")),
        "value": number_value(row.get("v")),
        "sigma": number_value(row.get("s")),
        "speed": number_value(row.get("s")) if row.get("v") is None else None,
        "direction": number_value(row.get("d")),
        "direction_text": text_value(row.get("dr")),
        "gust": number_value(row.get("g")),
        "quality": text_value(row.get("q")),
        "flags": text_value(row.get("f")),
    }


def _coops_observations(
    records: list[dict[str, JsonValue]],
    *,
    station: dict[str, JsonValue],
    product: str,
    unit: str,
    time_zone: str,
) -> list[Primitive]:
    primitives: list[Primitive] = []
    station_id = station.get("id")
    for record in records:
        observed_at = parse_datetime(record.get("time"))
        if observed_at is not None and time_zone == "gmt":
            observed_at = observed_at.replace(tzinfo=UTC)
        value = record.get("value")
        if value is None:
            value = record.get("speed")
        primitives.append(
            Observation(
                id=primitive_id("noaa-coops", product, station_id, record.get("time")),
                provider="noaa-coops",
                title=f"{station.get('name') or station_id} {product} at {record.get('time')}",
                metric=product,
                value=value,
                unit=unit,
                observed_at=observed_at,
                dimensions={"station": str(station_id), "time_zone": time_zone},
                attributes=dict(record),
            )
        )
    return primitives


class UsgsSitesOptions(BaseModel, extra="forbid"):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    radius_km: float = Field(default=25, ge=0.5, le=100)
    site_type_code: str | None = Field(default=None, min_length=1, max_length=8)
    limit: int = Field(default=20, ge=1, le=200)


class UsgsReadingsOptions(BaseModel, extra="forbid"):
    monitoring_location_id: str = Field(min_length=3, max_length=40, pattern=r"^[A-Za-z0-9-]+$")
    parameter_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    limit: int = Field(default=20, ge=1, le=200)


class UsgsWaterAdapter(SourceAdapter):
    provider_id = "usgs-water"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="USGS Water Data",
            description="Find USGS monitoring locations near coordinates and read latest values.",
            homepage="https://waterdata.usgs.gov",
            license="U.S. Government public domain data; USGS terms apply",
            attribution="U.S. Geological Survey",
            capabilities=(
                CapabilityDescriptor(
                    id="sites.nearby",
                    summary="List USGS monitoring locations within a radius of coordinates.",
                    input_model=UsgsSitesOptions,
                ),
                CapabilityDescriptor(
                    id="readings.latest",
                    summary="Read the latest continuous values for a monitoring location.",
                    input_model=UsgsReadingsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"sites.nearby", "readings.latest"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "sites.nearby":
            return await self._sites(cast(UsgsSitesOptions, options))
        if capability_id == "readings.latest":
            return await self._readings(cast(UsgsReadingsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _sites(self, options: UsgsSitesOptions) -> AdapterResult:
        lat_delta = options.radius_km / 110.574
        lon_delta = options.radius_km / (111.320 * math.cos(math.radians(options.latitude)))
        west = max(-180.0, options.longitude - lon_delta)
        east = min(180.0, options.longitude + lon_delta)
        south = max(-90.0, options.latitude - lat_delta)
        north = min(90.0, options.latitude + lat_delta)
        bbox = [west, south, east, north]
        params: dict[str, str | int | float | bool | None] = {
            "bbox": ",".join(f"{value:.6f}" for value in bbox),
            "limit": 200,
            "f": "json",
        }
        if options.site_type_code:
            params["site_type_code"] = options.site_type_code
        result = await self._http.get(
            "https://api.waterdata.usgs.gov/ogcapi/v1/collections/monitoring-locations/items",
            allowed_hosts=WATERDATA_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="USGS monitoring locations")
        features = as_list(body.get("features"))
        if features is None:
            raise UpstreamError("USGS response has no features array")
        nearby: list[tuple[float, dict[str, JsonValue]]] = []
        read = 0
        for record in map(_usgs_site, features):
            if record is None:
                continue
            lat, lon = number_value(record["latitude"]), number_value(record["longitude"])
            if lat is None or lon is None:
                continue
            read += 1
            distance = _haversine_km(options.latitude, options.longitude, lat, lon)
            if distance <= options.radius_km:
                record["distance_km"] = round(distance, 3)
                nearby.append((distance, record))
        nearby.sort(key=lambda pair: (pair[0], str(pair[1]["id"])))
        records = [record for _, record in nearby[:options.limit]]
        return AdapterResult(
            data={
                "bbox": bbox,
                "sites": records,
                "count": len(records),
                "radius_km": options.radius_km,
                "screened": len(features),
                **unread_note(len(features) - read, len(features), context="USGS sites"),
                "limitations": (
                    "Distances are great-circle estimates. Only sites with coordinates on "
                    "the first publisher page are considered, sorted by distance."
                ),
            },
            source_urls=[result.url],
            primitives=[
                Place(
                    id=primitive_id("usgs-water", record["id"]),
                    provider="usgs-water",
                    title=str(record["name"]),
                    name=str(record["name"]),
                    latitude=number_value(record["latitude"]),
                    longitude=number_value(record["longitude"]),
                    address=", ".join(
                        str(part) for part in (record["county_name"], record["state_name"]) if part
                    )
                    or None,
                    place_type=str(record["site_type"]) if record["site_type"] else None,
                    url=str(record["url"]) if record["url"] else None,
                    identifiers={"usgs_site": str(record["id"])},
                    attributes=dict(record),
                )
                for record in records
            ],
            attribution="U.S. Geological Survey",
        )

    async def _readings(self, options: UsgsReadingsOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "monitoring_location_id": options.monitoring_location_id,
            "limit": options.limit,
            "f": "json",
        }
        if options.parameter_code:
            params["parameter_code"] = options.parameter_code
        result = await self._http.get(
            "https://api.waterdata.usgs.gov/ogcapi/v1/collections/latest-continuous/items",
            allowed_hosts=WATERDATA_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="USGS latest continuous values")
        features = as_list(body.get("features"))
        if features is None:
            raise UpstreamError("USGS response has no features array")
        records = [record for record in map(_usgs_reading, features) if record is not None]
        note = unread_note(len(features) - len(records), len(features), context="USGS readings")
        records = records[: options.limit]
        return AdapterResult(
            data={
                "monitoring_location_id": options.monitoring_location_id,
                "parameter_code": options.parameter_code,
                "readings": records,
                "count": len(records),
                **note,
            },
            source_urls=[result.url],
            primitives=[
                Observation(
                    id=primitive_id("usgs-water", record["time_series_id"] or record["id"]),
                    provider="usgs-water",
                    title=(
                        f"{record['monitoring_location_id']} {record['parameter_code']} "
                        f"at {record['time']}"
                    ),
                    metric=f"usgs_parameter_{record['parameter_code']}",
                    value=record["value"],
                    unit=text_value(record["unit"]),
                    observed_at=parse_datetime(record["time"]),
                    dimensions={"monitoring_location_id": str(record["monitoring_location_id"])},
                    attributes=dict(record),
                )
                for record in records
            ],
            attribution="U.S. Geological Survey",
        )


def _usgs_geometry(item: dict[str, JsonValue]) -> tuple[float | None, float | None]:
    geometry = as_dict(item.get("geometry")) or {}
    coordinates = as_list(geometry.get("coordinates"))
    if not coordinates or len(coordinates) < 2:
        return None, None
    return number_value(coordinates[1]), number_value(coordinates[0])


def _usgs_site(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None:
        return None
    properties = as_dict(item.get("properties")) or {}
    identifier = text_value(properties.get("id"))
    name = text_value(properties.get("monitoring_location_name"))
    if identifier is None or name is None:
        return None
    latitude, longitude = _usgs_geometry(item)
    number = text_value(properties.get("monitoring_location_number"))
    return {
        "id": identifier,
        "name": name,
        "monitoring_location_number": number,
        "agency_name": text_value(properties.get("agency_name")),
        "site_type": text_value(properties.get("site_type")),
        "site_type_code": text_value(properties.get("site_type_code")),
        "state_name": text_value(properties.get("state_name")),
        "county_name": text_value(properties.get("county_name")),
        "altitude": number_value(properties.get("altitude")),
        "horizontal_datum": text_value(properties.get("original_horizontal_datum")),
        "latitude": latitude,
        "longitude": longitude,
        "url": f"https://waterdata.usgs.gov/monitoring-location/{identifier}/",
    }


def _usgs_reading(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None:
        return None
    properties = as_dict(item.get("properties")) or {}
    location = text_value(properties.get("monitoring_location_id"))
    parameter = text_value(properties.get("parameter_code"))
    if location is None or parameter is None:
        return None
    return {
        "id": text_value(item.get("id")),
        "time_series_id": text_value(properties.get("time_series_id")),
        "monitoring_location_id": location,
        "parameter_code": parameter,
        "statistic_id": text_value(properties.get("statistic_id")),
        "value": number_value(properties.get("value")),
        "raw_value": text_value(properties.get("value")),
        "unit": text_value(properties.get("unit_of_measure")),
        "time": text_value(properties.get("time")),
        "approval_status": text_value(properties.get("approval_status")),
        "qualifier": properties.get("qualifier"),
        "url": (
            f"https://waterdata.usgs.gov/monitoring-location/{location}/"
            f"#parameterCode={parameter}&time=latest"
        ),
    }


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        PhotonAdapter(http),
        ZippopotamAdapter(http),
        EonetAdapter(http),
        NoaaCoopsAdapter(http),
        UsgsWaterAdapter(http),
    ]
