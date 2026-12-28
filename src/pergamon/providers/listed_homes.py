"""Official public home listings: HUD FHA REO homes and NYC Housing Connect lotteries.

Neither feed carries a list price. The HUD layer is a periodic snapshot, not a live
listing page, and the NYC dataset names lotteries rather than individual units.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal, cast
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Event, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

HUD_LAYER = (
    "https://services.arcgis.com/VTyQ9soqVukalItT/arcgis/rest/services/SF_REO/FeatureServer/0"
)
HUD_HOMEPAGE = "https://www.hud.gov/program_offices/housing/sfh/reo"
NYC_LOTTERIES = "https://data.cityofnewyork.us/resource/vy5i-a666.json"
NYC_BUILDINGS = "https://data.cityofnewyork.us/resource/nibs-na6y.json"
NYC_HOMEPAGE = "https://housingconnect.nyc.gov/PublicWeb/"
NYC_TZ = ZoneInfo("America/New_York")
BOROUGHS = {
    "BX": "Bronx",
    "BK": "Brooklyn",
    "MN": "Manhattan",
    "QN": "Queens",
    "SI": "Staten Island",
}

HUD_LIMITATIONS = (
    "No list price, bed or bath counts or sale status are published in this layer.",
    "Rows are a HUD snapshot of FHA REO homes; a row is not confirmation the home is "
    "currently for sale. Check HUD Home Store before relying on it.",
    "date_acquired is when HUD took title, not when the home was listed.",
    "Coordinates are geocoded to a street segment or ZIP+4 centroid and may be approximate.",
    "count is the number of rows in this answer. It is no total, and it does not say how many "
    "homes any company owns or manages.",
)
NYC_LIMITATIONS = (
    "Rows are advertised lotteries, not individual units, and carry no rent or sale price.",
    "Only status 'Active' means applications are open; other statuses are past lotteries.",
    "Covers lotteries advertised since July 2020. Excludes mini lotteries and "
    "Mitchell-Lama waiting lists.",
    "Street addresses come from the by-building dataset and are absent for some lotteries.",
    "unit_count is the number of homes offered in that one lottery. It is not the size of the "
    "building, and not how many homes a developer owns or a manager runs.",
    "count is the number of lotteries in this answer and no total.",
)


class ReoOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None, pattern=r"^[A-Za-z]{2}$", description="Two-letter state code, e.g. TX"
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        pattern=r"^[A-Za-z][A-Za-z .'-]*$",
        description="Exact city name, case-insensitive",
    )
    zip_code: str | None = Field(default=None, pattern=r"^[0-9]{5}$")
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)


class LotteryOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    status: Literal["Active", "Tenant Selection", "Closed", "All Units Filled"] | None = Field(
        default="Active",
        description="Lottery status. 'Active' means applications are open. None for every status.",
    )
    development_type: Literal["Rental", "Owner"] | None = None
    borough: Literal["BX", "BK", "MN", "QN", "SI"] | None = None
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)


def _text(value: JsonValue | None) -> str | None:
    if value is None:
        return None
    cleaned = " ".join(str(value).split())
    return cleaned or None


def _epoch_ms(value: JsonValue | None) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)


def _nyc_date(value: JsonValue | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=NYC_TZ)
    except ValueError:
        return None


def _float(value: JsonValue | None) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _sql_quote(value: str) -> str:
    return value.replace("'", "''")


class ListedHomesAdapter(SourceAdapter):
    provider_id = "listed-homes"

    def __init__(self, http: HttpGateway, *, hud_timeout: float | None = None) -> None:
        self._http = http
        self._hud_timeout = hud_timeout
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Official public home listings",
            description=(
                "HUD FHA single family REO homes for sale (US) and NYC Housing Connect "
                "affordable housing lotteries. Official feeds without list prices."
            ),
            homepage=HUD_HOMEPAGE,
            license=(
                "HUD open data (no warranty; see HUD terms) and NYC Open Data Terms of Use. "
                "Check each before reuse."
            ),
            attribution=(
                "U.S. Department of Housing and Urban Development; "
                "NYC Department of Housing Preservation and Development"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="reo.search",
                    summary=(
                        "HUD FHA single family REO homes: address, case number, coordinates. "
                        "US-wide snapshot, no price."
                    ),
                    input_model=ReoOptions,
                ),
                CapabilityDescriptor(
                    id="housing-lotteries.search",
                    summary=(
                        "NYC Housing Connect lotteries: name, address, unit mix, application "
                        "window. Defaults to open (Active) lotteries."
                    ),
                    input_model=LotteryOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"reo.search", "housing-lotteries.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "reo.search" and isinstance(options, ReoOptions):
            return await self._reo(options)
        if capability_id == "housing-lotteries.search" and isinstance(options, LotteryOptions):
            return await self._lotteries(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _reo(self, options: ReoOptions) -> AdapterResult:
        hosts = ("services.arcgis.com",)
        clauses = ["1=1"]
        if options.state:
            clauses.append(f"STATE_CODE='{options.state.upper()}'")
        if options.city:
            clauses.append(f"UPPER(CITY)='{_sql_quote(options.city.upper())}'")
        if options.zip_code:
            clauses.append(f"DISPLAY_ZIP_CODE={int(options.zip_code)}")
        meta = await self._http.get(
            HUD_LAYER, allowed_hosts=hosts, params={"f": "json"}, timeout_seconds=self._hud_timeout
        )
        ensure_success(meta, provider=self.provider_id)
        layer = as_object(meta.json(), context="HUD layer metadata")
        if "error" in layer:
            raise UpstreamError("HUD layer metadata request failed")
        editing = layer.get("editingInfo")
        last_edit = _epoch_ms(
            editing.get("dataLastEditDate") if isinstance(editing, dict) else None
        )
        result = await self._http.get(
            f"{HUD_LAYER}/query",
            allowed_hosts=hosts,
            timeout_seconds=self._hud_timeout,
            params={
                "where": " AND ".join(clauses),
                "outFields": "*",
                "orderByFields": "OBJECTID",
                "resultRecordCount": options.limit,
                "resultOffset": options.offset,
                "returnGeometry": "false",
                "f": "json",
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="HUD REO query")
        if "error" in payload:
            raise UpstreamError("HUD REO query was rejected upstream")
        rows = [
            as_object(as_object(item).get("attributes"), context="HUD REO attributes")
            for item in as_list(payload.get("features"), context="HUD REO features")
        ]
        homes: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            case = _text(row.get("CASE_NUM"))
            if case is None:
                raise UpstreamError("HUD REO row has no case number")
            street = _text(row.get("ADDRESS"))
            city, state = _text(row.get("CITY")), _text(row.get("STATE_CODE"))
            zip_raw = row.get("DISPLAY_ZIP_CODE")
            zip_code = f"{zip_raw:05d}" if isinstance(zip_raw, int) and zip_raw > 0 else None
            locality = ", ".join(
                part for part in (city, " ".join(p for p in (state, zip_code) if p)) if part
            )
            address = ", ".join(part for part in (street, locality) if part) or None
            acquired = _epoch_ms(row.get("DATE_ACQUIRED"))
            lat, lon = _float(row.get("MAP_LATITUDE")), _float(row.get("MAP_LONGITUDE"))
            home: dict[str, JsonValue] = {
                "case_number": case,
                "address": address,
                "city": city,
                "state": state,
                "zip_code": zip_code,
                "latitude": lat,
                "longitude": lon,
                "date_acquired": acquired.date().isoformat() if acquired else None,
                "list_price": None,
            }
            homes.append(home)
            primitives.append(
                Place(
                    id=f"listed-homes:hud-reo:{case}",
                    provider=self.provider_id,
                    title=address or f"HUD REO case {case}",
                    name=address or f"HUD REO case {case}",
                    address=address,
                    latitude=lat if lat is not None and -90 <= lat <= 90 else None,
                    longitude=lon if lon is not None and -180 <= lon <= 180 else None,
                    place_type="hud_reo_home",
                    updated_at=last_edit,
                    url=HUD_HOMEPAGE,
                    identifiers={"fha_case_number": case},
                    summary="HUD FHA REO home in a periodic snapshot. No list price published.",
                    attributes={"date_acquired": home["date_acquired"], "list_price": None},
                )
            )
        data: dict[str, JsonValue] = {
            "homes": cast(JsonValue, homes),
            "count": len(homes),
            "scope": "United States, FHA single family REO homes",
            "layer_last_edited": last_edit.isoformat() if last_edit else None,
            "limitations": list(HUD_LIMITATIONS),
        }
        more = payload.get("exceededTransferLimit") is True
        return AdapterResult(
            data=data,
            primitives=primitives,
            source_urls=[meta.url, result.url],
            upstream_status=result.status_code,
            page=Page(next_cursor=str(options.offset + len(rows)) if more else None),
            attribution="U.S. Department of Housing and Urban Development",
        )

    async def _lotteries(self, options: LotteryOptions) -> AdapterResult:
        hosts = ("data.cityofnewyork.us",)
        clauses: list[str] = []
        if options.status:
            clauses.append(f"lottery_status='{options.status}'")
        if options.development_type:
            clauses.append(f"development_type='{options.development_type}'")
        if options.borough:
            clauses.append(f"borough='{options.borough}'")
        params: dict[str, str | int] = {
            "$order": "lottery_end_date DESC, lottery_id",
            "$limit": options.limit,
            "$offset": options.offset,
        }
        if clauses:
            params["$where"] = " AND ".join(clauses)
        result = await self._http.get(NYC_LOTTERIES, allowed_hosts=hosts, params=params)
        ensure_success(result, provider=self.provider_id)
        rows = [
            as_object(item, context="NYC lottery row")
            for item in as_list(result.json(), context="NYC lotteries")
        ]
        urls = [result.url]
        buildings: dict[str, list[dict[str, JsonValue]]] = {}
        ids = [_text(row.get("lottery_id")) for row in rows]
        if any(not i or not i.isdigit() for i in ids):
            raise UpstreamError("NYC lottery row has an invalid lottery_id")
        unread: list[str] = []
        if ids:
            id_list = ",".join(f"'{i}'" for i in ids)
            try:
                found = await self._http.get(
                    NYC_BUILDINGS,
                    allowed_hosts=hosts,
                    params={"$where": f"lottery_id in ({id_list})", "$limit": 5000},
                )
                ensure_success(found, provider=self.provider_id)
                for item in as_list(found.json(), context="NYC lottery buildings"):
                    building = as_object(item, context="NYC lottery building")
                    buildings.setdefault(str(building.get("lottery_id")), []).append(building)
                urls.append(found.url)
            except UpstreamError:
                buildings = {}
                unread = ["The street addresses could not be read now. Try the same call again."]
        lotteries: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for row in rows:
            lottery_id = str(_text(row.get("lottery_id")))
            name = _text(row.get("lottery_name")) or f"Housing Connect lottery {lottery_id}"
            addresses: list[str] = []
            for building in buildings.get(lottery_id, []):
                street = _text(
                    f"{building.get('house_number') or ''} {building.get('street_name') or ''}"
                )
                borough = BOROUGHS.get(str(building.get("borough")), "")
                zip_code = _text(building.get("address_zipcode"))
                parts = [p for p in (street, borough, f"NY {zip_code}" if zip_code else "NY") if p]
                address = ", ".join(parts)
                if street and address not in addresses:
                    addresses.append(address)
            opens, closes = (
                _nyc_date(row.get("lottery_start_date")),
                _nyc_date(row.get("lottery_end_date")),
            )
            lat, lon = _float(row.get("latitude")), _float(row.get("longitude"))
            lottery: dict[str, JsonValue] = {
                "lottery_id": lottery_id,
                "name": name,
                "status": _text(row.get("lottery_status")),
                "development_type": _text(row.get("development_type")),
                "borough": _text(row.get("borough")),
                "zip_code": _text(row.get("postcode")),
                "addresses": cast(JsonValue, addresses),
                "unit_count": _text(row.get("unit_count")),
                "applications_open": opens.date().isoformat() if opens else None,
                "applications_close": closes.date().isoformat() if closes else None,
                "latitude": lat,
                "longitude": lon,
                "price": None,
            }
            lotteries.append(lottery)
            offered = lottery["unit_count"]
            primitives.append(
                Event(
                    id=f"listed-homes:nyc-housing-connect:{lottery_id}",
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    start_at=opens,
                    end_at=closes,
                    location="; ".join(addresses) or _text(row.get("postcode")),
                    organizer="NYC Department of Housing Preservation and Development",
                    url=NYC_HOMEPAGE,
                    identifiers={"housing_connect_lottery_id": lottery_id},
                    labels=[s for s in (_text(row.get("lottery_status")),) if s],
                    summary=(
                        f"{lottery['status']} {lottery['development_type']} lottery. "
                        + (f"It offers {offered} homes. " if offered else "")
                        + "No price published."
                    ),
                    attributes={
                        k: lottery[k] for k in ("unit_count", "borough", "latitude", "longitude")
                    },
                )
            )
        data: dict[str, JsonValue] = {
            "lotteries": cast(JsonValue, lotteries),
            "count": len(lotteries),
            "scope": "New York City, Housing Connect lotteries advertised since July 2020",
            "status_filter": options.status,
            "limitations": [*unread, *NYC_LIMITATIONS],
        }
        return AdapterResult(
            data=data,
            primitives=primitives,
            source_urls=urls,
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(options.offset + len(rows)) if len(rows) == options.limit else None
            ),
            partial=bool(unread),
            attribution="NYC Department of Housing Preservation and Development",
        )


def build_adapters(http: HttpGateway, *, hud_timeout: float | None = None) -> list[SourceAdapter]:
    return [ListedHomesAdapter(http, hud_timeout=hud_timeout)]
