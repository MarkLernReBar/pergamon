"""Stays: the South Tyrol Open Data Hub tourism content API (accommodation directory and seasons).

The open dataset publishes a reduced accommodation directory. Live availability, room
prices and room lists are not open data on this API (the availability check is documented as
"NOT AVAILABLE AS OPEN DATA"), so every result carries explicit ``limits`` instead of guesses.
"""

from __future__ import annotations

from datetime import date
from typing import Literal, Self, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    number_value,
    parse_datetime,
    primitive_id,
    text_value,
)
from pergamon.primitives import Event, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_object, unread_note

ODH_HOSTS = ("tourism.api.opendatahub.com",)
ODH_BASE = "https://tourism.api.opendatahub.com/v1"
ODH_ATTRIBUTION = (
    "Open Data Hub South Tyrol (NOI Techpark), data from LTS and other tourism sources"
)
ODH_LICENSE = (
    "Per record: CC0 for LTS South Tyrol records; discoverswiss records are CC BY or CC BY-SA"
)

TYPE_BITMASK = {
    "hotel_pension": 1,
    "bed_breakfast": 2,
    "farm": 4,
    "camping": 8,
    "youth": 16,
    "mountain": 32,
    "apartment": 64,
}
ACCOMMODATION_FIELDS = (
    "Id,Self,Active,Source,Shortname,AccoDetail,AccoTypeId,AccoCategoryId,Altitude,Latitude,"
    "Longitude,LocationInfo,Features,AccoOverview,HasRoom,HasApartment,IsBookable,LicenseInfo,_Meta"
)
SEASON_FIELDS = "Id,Self,Shortname,Detail,OperationSchedule,Type,SubType,GpsInfo,LicenseInfo,_Meta"
LIMITS: dict[str, JsonValue] = {
    "live_availability": False,
    "prices": False,
    "rooms": False,
    "capacity": "max_persons is published only on some records and is null otherwise",
    "reason": (
        "The Open Data Hub documents its availability check as not available as open data, and "
        "the open AccommodationRoom list is empty. This capability reads the directory only."
    ),
}

Language = Literal["en", "de", "it"]


class AccommodationSearchOptions(BaseModel, extra="forbid"):
    query: str | None = Field(default=None, min_length=2, max_length=80)
    accommodation_type: (
        Literal[
            "hotel_pension", "bed_breakfast", "farm", "camping", "youth", "mountain", "apartment"
        ]
        | None
    ) = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    radius_m: int | None = Field(default=None, ge=1, le=50_000)
    source: Literal["lts", "discoverswiss"] = "lts"
    language: Language = "en"
    limit: int = Field(default=20, ge=1, le=50)
    page: int = Field(default=1, ge=1, le=1000)

    @model_validator(mode="after")
    def _geo_filter_is_complete(self) -> Self:
        if len({self.latitude is None, self.longitude is None, self.radius_m is None}) != 1:
            raise ValueError("latitude, longitude and radius_m must be given together")
        return self


class AccommodationDetailOptions(BaseModel, extra="forbid"):
    accommodation_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")
    language: Language = "en"


class OperatingSeasonOptions(BaseModel, extra="forbid"):
    query: str | None = Field(default=None, min_length=2, max_length=80)
    window_start: date | None = None
    window_end: date | None = None
    language: Language = "en"
    limit: int = Field(default=20, ge=1, le=50)
    page: int = Field(default=1, ge=1, le=1000)

    @model_validator(mode="after")
    def _window_is_ordered(self) -> Self:
        if (self.window_start is None) != (self.window_end is None):
            raise ValueError("window_start and window_end must be given together")
        if self.window_start and self.window_end and self.window_start > self.window_end:
            raise ValueError("window_start must not be after window_end")
        return self


def _localized(value: JsonValue | None, language: str) -> str | None:
    row = as_dict(value)
    if row is None:
        return None
    return text_value(row.get(language)) or next(
        (text for text in (text_value(item) for item in row.values()) if text), None
    )


def _is_closed_data(row: dict[str, JsonValue]) -> bool:
    """The hub still serves some records whose own licence says ClosedData; never republish them."""
    licence = as_dict(row.get("LicenseInfo")) or {}
    return licence.get("ClosedData") is True


def _info_name(location: dict[str, JsonValue], key: str, language: str) -> str | None:
    info = as_dict(location.get(key))
    return _localized(info.get("Name"), language) if info else None


def _accommodation_record(row: dict[str, JsonValue], language: str) -> dict[str, JsonValue] | None:
    accommodation_id = text_value(row.get("Id"))
    detail_map = as_dict(row.get("AccoDetail")) or {}
    detail = as_dict(detail_map.get(language)) or next(
        (as_dict(item) for item in detail_map.values() if as_dict(item)), None
    )
    name = (text_value(detail.get("Name")) if detail else None) or text_value(row.get("Shortname"))
    if accommodation_id is None or name is None:
        return None
    location = as_dict(row.get("LocationInfo")) or {}
    meta = as_dict(row.get("_Meta")) or {}
    licence = as_dict(row.get("LicenseInfo")) or {}
    overview = as_dict(row.get("AccoOverview")) or {}
    max_persons = int_value(overview.get("MaxPersons"))
    features = [
        label
        for item in as_list(row.get("Features")) or []
        if (label := text_value((as_dict(item) or {}).get("Name")))
    ]
    street = text_value(detail.get("Street")) if detail else None
    zip_code = text_value(detail.get("Zip")) if detail else None
    city = text_value(detail.get("City")) if detail else None
    return {
        "id": accommodation_id,
        "name": name,
        "type": text_value(row.get("AccoTypeId")),
        "category": text_value(row.get("AccoCategoryId")),
        "street": street,
        "postal_code": zip_code,
        "city": city,
        "municipality": _info_name(location, "MunicipalityInfo", language),
        "tourism_association": _info_name(location, "TvInfo", language),
        "region": _info_name(location, "RegionInfo", language),
        "latitude": number_value(row.get("Latitude")),
        "longitude": number_value(row.get("Longitude")),
        "altitude_m": number_value(row.get("Altitude")),
        "max_persons": max_persons if max_persons else None,
        "has_rooms": row.get("HasRoom") if isinstance(row.get("HasRoom"), bool) else None,
        "has_apartments": (
            row.get("HasApartment") if isinstance(row.get("HasApartment"), bool) else None
        ),
        "features": cast(JsonValue, features),
        "active": row.get("Active") if isinstance(row.get("Active"), bool) else None,
        "data_source": text_value(row.get("Source")),
        "license": text_value(licence.get("License")),
        "license_holder": text_value(licence.get("LicenseHolder")),
        "last_update": text_value(meta.get("LastUpdate")),
        "hub_url": text_value(row.get("Self")),
    }


def _accommodation_place(record: dict[str, JsonValue]) -> Place:
    address = ", ".join(
        part
        for part in (
            text_value(record.get("street")),
            " ".join(
                part
                for part in (text_value(record.get("postal_code")), text_value(record.get("city")))
                if part
            ),
        )
        if part
    )
    name = cast(str, record["name"])
    labels = [
        label
        for label in (text_value(record.get("type")), text_value(record.get("category")))
        if label
    ]
    return Place(
        id=primitive_id("odh-stays", "accommodation", record["id"]),
        provider="odh-stays",
        title=name,
        name=name,
        url=text_value(record.get("hub_url")),
        latitude=cast(float | None, record.get("latitude")),
        longitude=cast(float | None, record.get("longitude")),
        address=address or None,
        place_type="accommodation",
        labels=labels,
        attributes=record,
    )


def _page_info(body: dict[str, JsonValue], page: int) -> Page:
    total = int_value(body.get("TotalResults"))
    return Page(
        next_cursor=str(page + 1) if text_value(body.get("NextPage")) else None, total=total
    )


def _schedule_rows(
    row: dict[str, JsonValue], options: OperatingSeasonOptions
) -> list[dict[str, JsonValue]]:
    schedules: list[dict[str, JsonValue]] = []
    for item in as_list(row.get("OperationSchedule")) or []:
        entry = as_dict(item)
        if entry is None:
            continue
        start = parse_datetime(entry.get("Start"))
        stop = parse_datetime(entry.get("Stop"))
        overlaps: bool | None = None
        if options.window_start and options.window_end and start and stop:
            overlaps = start.date() <= options.window_end and stop.date() >= options.window_start
        schedules.append(
            {
                "name": _localized(entry.get("OperationscheduleName"), options.language),
                "start": start.date().isoformat() if start else None,
                "stop": stop.date().isoformat() if stop else None,
                "overlaps_window": overlaps,
            }
        )
    return schedules


class StaysAdapter(SourceAdapter):
    provider_id = "odh-stays"
    discovery_hosts = ODH_HOSTS

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="South Tyrol Open Data Hub Stays",
            description=(
                "Search the South Tyrol accommodation directory and published operating "
                "seasons. No live availability or prices: the hub does not publish them as open "
                "data."
            ),
            homepage="https://docs.opendatahub.com/use-data/content-api/reference/",
            license=ODH_LICENSE,
            attribution=ODH_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="accommodations.search",
                    summary=(
                        "Search accommodations by name, type or location with address, "
                        "coordinates, category, features and licence. Not availability or prices."
                    ),
                    input_model=AccommodationSearchOptions,
                ),
                CapabilityDescriptor(
                    id="accommodations.detail",
                    summary="Read one accommodation record by its Open Data Hub id.",
                    input_model=AccommodationDetailOptions,
                ),
                CapabilityDescriptor(
                    id="operating_seasons.search",
                    summary=(
                        "List published operating seasons (start and stop dates) for South Tyrol "
                        "lifts, slopes and activities, flagged against an optional date range."
                    ),
                    input_model=OperatingSeasonOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"accommodations.search", "accommodations.detail", "operating_seasons.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "accommodations.search":
            return await self._search(cast(AccommodationSearchOptions, options))
        if capability_id == "accommodations.detail":
            return await self._detail(cast(AccommodationDetailOptions, options))
        if capability_id == "operating_seasons.search":
            return await self._seasons(cast(OperatingSeasonOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: AccommodationSearchOptions) -> AdapterResult:
        params: dict[str, str | int] = {
            "source": options.source,
            "language": options.language,
            "pagesize": options.limit,
            "pagenumber": options.page,
            "removenullvalues": "true",
            "fields": ACCOMMODATION_FIELDS,
        }
        if options.query:
            params["searchfilter"] = options.query
        if options.accommodation_type:
            params["typefilter"] = TYPE_BITMASK[options.accommodation_type]
        if options.latitude is not None and options.longitude is not None and options.radius_m:
            params["latitude"] = str(options.latitude)
            params["longitude"] = str(options.longitude)
            params["radius"] = options.radius_m
        result = await self._http.get(
            f"{ODH_BASE}/Accommodation", allowed_hosts=ODH_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Open Data Hub accommodation list")
        rows = as_list(body.get("Items"))
        if rows is None:
            raise UpstreamError("Open Data Hub accommodation list has no Items array")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        excluded = 0
        for value in rows:
            row = as_dict(value)
            if row is not None and _is_closed_data(row):
                excluded += 1
                continue
            record = _accommodation_record(row, options.language) if row else None
            if record is None:
                continue
            records.append(record)
            primitives.append(_accommodation_place(record))
        sent = len(rows) - excluded
        note = unread_note(sent - len(records), sent, context="the Open Data Hub answer")
        return AdapterResult(
            data={
                "accommodations": cast(JsonValue, records),
                "count": len(records),
                "excluded_closed_data": excluded,
                "limits": LIMITS,
                **note,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=_page_info(body, options.page),
            primitives=primitives,
            license=ODH_LICENSE,
            attribution=ODH_ATTRIBUTION,
        )

    async def _detail(self, options: AccommodationDetailOptions) -> AdapterResult:
        result = await self._http.get(
            f"{ODH_BASE}/Accommodation/{options.accommodation_id}",
            allowed_hosts=ODH_HOSTS,
            params={"language": options.language, "removenullvalues": "true"},
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Open Data Hub has no accommodation {options.accommodation_id}")
        ensure_success(result, provider=self.provider_id)
        row = as_object(result.json(), context="Open Data Hub accommodation")
        if _is_closed_data(row):
            raise ResourceNotFound(
                f"Accommodation {options.accommodation_id} is closed data and is not returned"
            )
        record = _accommodation_record(row, options.language)
        if record is None:
            raise UpstreamError("Open Data Hub accommodation has no id or name")
        return AdapterResult(
            data={"accommodation": record, "limits": LIMITS},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=[_accommodation_place(record)],
            license=ODH_LICENSE,
            attribution=ODH_ATTRIBUTION,
        )

    async def _seasons(self, options: OperatingSeasonOptions) -> AdapterResult:
        params: dict[str, str | int] = {
            "rawfilter": "isnotnull(OperationSchedule.0)",
            "language": options.language,
            "pagesize": options.limit,
            "pagenumber": options.page,
            "removenullvalues": "true",
            "fields": SEASON_FIELDS,
        }
        if options.query:
            params["searchfilter"] = options.query
        result = await self._http.get(
            f"{ODH_BASE}/ODHActivityPoi", allowed_hosts=ODH_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Open Data Hub activity list")
        rows = as_list(body.get("Items"))
        if rows is None:
            raise UpstreamError("Open Data Hub activity list has no Items array")
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        excluded = 0
        for value in rows:
            row = as_dict(value)
            if row is None:
                continue
            if _is_closed_data(row):
                excluded += 1
                continue
            poi_id = text_value(row.get("Id"))
            detail = as_dict(row.get("Detail")) or {}
            titles: dict[str, JsonValue] = {
                key: (as_dict(item) or {}).get("Title") for key, item in detail.items()
            }
            title = _localized(titles, options.language) or text_value(row.get("Shortname"))
            schedules = _schedule_rows(row, options)
            if poi_id is None or title is None or not schedules:
                continue
            licence = as_dict(row.get("LicenseInfo")) or {}
            records.append(
                {
                    "id": poi_id,
                    "name": title,
                    "type": text_value(row.get("Type")),
                    "subtype": text_value(row.get("SubType")),
                    "schedules": cast(JsonValue, schedules),
                    "license": text_value(licence.get("License")),
                    "hub_url": text_value(row.get("Self")),
                }
            )
            for schedule in schedules:
                start = parse_datetime(schedule["start"])
                stop = parse_datetime(schedule["stop"])
                label = text_value(schedule.get("name")) or "season"
                primitives.append(
                    Event(
                        id=primitive_id(
                            "odh-stays", "season", poi_id, schedule["start"], schedule["stop"]
                        ),
                        provider=self.provider_id,
                        title=f"{title}: {label}",
                        name=f"{title}: {label}",
                        url=text_value(row.get("Self")),
                        start_at=start,
                        end_at=stop,
                        attributes=schedule,
                    )
                )
        sent = len(rows) - excluded
        note = unread_note(sent - len(records), sent, context="the Open Data Hub answer")
        return AdapterResult(
            data={
                "window_start": options.window_start.isoformat() if options.window_start else None,
                "window_end": options.window_end.isoformat() if options.window_end else None,
                "seasons": cast(JsonValue, records),
                "count": len(records),
                "excluded_closed_data": excluded,
                "limits": {
                    "covers": "lifts, slopes and activities, not lodging",
                    "overlap_flag": "overlaps_window is set per schedule, rows are never dropped",
                },
                **note,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=_page_info(body, options.page),
            primitives=primitives,
            license=ODH_LICENSE,
            attribution=ODH_ATTRIBUTION,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [StaysAdapter(http)]
