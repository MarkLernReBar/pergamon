"""US electric power plants (capacity, fuel mix, operator, location) from EIA public data.

Queries the official U.S. Energy Information Administration (EIA-860, EIA-860M, EIA-923)
``Power_Plants_in_the_US`` ArcGIS FeatureServer layer (~13,400+ operable US power plants)
with zero API keys and server-side SQL filtering.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Place, Primitive
from pergamon.providers.base import SourceAdapter

ARCGIS_HOST = "services2.arcgis.com"
_ALLOWED_HOSTS = (ARCGIS_HOST,)
LAYER_URL = (
    f"https://{ARCGIS_HOST}/FiaPA4ga0iQKduv3/arcgis/rest/services/"
    "Power_Plants_in_the_US/FeatureServer/0"
)
QUERY_URL = f"{LAYER_URL}/query"
HOMEPAGE = "https://atlas.eia.gov/datasets/eia::power-plants/about"
_TIMEOUT_SECONDS = 30.0
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")

_CODE_TO_STATE: dict[str, str] = {code: name.title() for name, code in US_STATES.items()}
_CODE_TO_STATE["DC"] = "District of Columbia"
_CODE_TO_STATE["PR"] = "Puerto Rico"
_STATE_NAME_TO_CODE: dict[str, str] = {
    name.casefold(): code for code, name in _CODE_TO_STATE.items()
}

FuelSource = Literal[
    "batteries",
    "biomass",
    "coal",
    "geothermal",
    "hydroelectric",
    "natural gas",
    "nuclear",
    "other",
    "petroleum",
    "pumped storage",
    "solar",
    "wind",
]
SortOrder = Literal["capacity_desc", "capacity_asc", "name"]

_FUEL_ALIASES: dict[str, FuelSource] = {
    "battery": "batteries",
    "batteries": "batteries",
    "storage": "batteries",
    "biomass": "biomass",
    "bio": "biomass",
    "coal": "coal",
    "geothermal": "geothermal",
    "geo": "geothermal",
    "hydro": "hydroelectric",
    "hydroelectric": "hydroelectric",
    "water": "hydroelectric",
    "gas": "natural gas",
    "natural gas": "natural gas",
    "natural_gas": "natural gas",
    "ng": "natural gas",
    "nuclear": "nuclear",
    "other": "other",
    "oil": "petroleum",
    "petroleum": "petroleum",
    "crude": "petroleum",
    "pumped storage": "pumped storage",
    "pumped_storage": "pumped storage",
    "solar": "solar",
    "wind": "wind",
}

_FUEL_MW_FIELDS: tuple[tuple[str, str], ...] = (
    ("Coal_MW", "coal"),
    ("NG_MW", "natural_gas"),
    ("Nuclear_MW", "nuclear"),
    ("Solar_MW", "solar"),
    ("Wind_MW", "wind"),
    ("Hydro_MW", "hydroelectric"),
    ("HydroPS_MW", "pumped_storage"),
    ("Crude_MW", "petroleum"),
    ("Bio_MW", "biomass"),
    ("Geo_MW", "geothermal"),
    ("Bat_MW", "batteries"),
    ("Other_MW", "other"),
)

_OUT_FIELDS = ",".join(
    [
        "FID",
        "Plant_Code",
        "Plant_Name",
        "Utility_ID",
        "Utility_Na",
        "sector_nam",
        "Street_Add",
        "City",
        "County",
        "State",
        "Zip",
        "PrimSource",
        "source_des",
        "tech_desc",
        "Install_MW",
        "Total_MW",
        *(field for field, _ in _FUEL_MW_FIELDS),
        "Source",
        "Period",
        "Longitude",
        "Latitude",
    ]
)


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = _EMAIL_RE.sub("", str(value))
    text = " ".join(text.split())
    if not text or text.upper() in ("NA", "N/A", "NONE", "NULL"):
        return None
    return text


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _as_int(value: object) -> int | None:
    number = _as_float(value)
    return int(round(number)) if number is not None else None


def _sql_quote(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()
    return cleaned.replace("'", "''")


def _normalize_state_name(value: str) -> str | None:
    cleaned = " ".join(re.findall(r"[a-z]+", value.casefold()))
    if not cleaned:
        return None
    upper = cleaned.replace(" ", "").upper()
    if upper in _CODE_TO_STATE:
        return _CODE_TO_STATE[upper]
    if cleaned in _STATE_NAME_TO_CODE:
        return _CODE_TO_STATE[_STATE_NAME_TO_CODE[cleaned]]
    code = US_STATES.get(cleaned)
    if code and code in STATE_CODES:
        return _CODE_TO_STATE[code]
    return None


class PowerPlantSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Search operable US electric power plants from EIA-860 / EIA-923."""

    plant_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Power plant name substring (for example, Palo Verde or Prairie Island).",
    )
    utility_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        description="Operating utility or owner name substring (for example, Duke Energy).",
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="US state two-letter code or full name (for example, TX or Texas).",
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="County name substring (for example, Maricopa or Harris).",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City name substring.",
    )
    fuel_source: FuelSource | None = Field(
        default=None,
        description=(
            "Primary energy source: batteries, biomass, coal, geothermal, hydroelectric, "
            "natural gas, nuclear, other, petroleum, pumped storage, solar, or wind."
        ),
    )
    min_capacity_mw: float | None = Field(
        default=None,
        ge=0,
        le=100_000,
        description="Minimum total net summer generating capacity in megawatts (MW).",
    )
    max_capacity_mw: float | None = Field(
        default=None,
        ge=0,
        le=100_000,
        description="Maximum total net summer generating capacity in megawatts (MW).",
    )
    sort: SortOrder = Field(
        default="capacity_desc",
        description="Sort plants by capacity_desc (default), capacity_asc, or name.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Maximum power plants to return.")
    offset: int = Field(default=0, ge=0, le=10_000, description="Power plants to skip for paging.")

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        resolved = _normalize_state_name(value)
        if resolved is None:
            raise ValueError(f"Unknown US state: {value!r}")
        return resolved

    @field_validator("fuel_source", mode="before")
    @classmethod
    def _validate_fuel(cls, value: object) -> object:
        if value is None or not isinstance(value, str):
            return value
        key = " ".join(value.casefold().split())
        return _FUEL_ALIASES.get(key, key)

    @model_validator(mode="after")
    def _check_range(self) -> PowerPlantSearchInput:
        if (
            self.min_capacity_mw is not None
            and self.max_capacity_mw is not None
            and self.min_capacity_mw > self.max_capacity_mw
        ):
            raise ValueError("min_capacity_mw cannot exceed max_capacity_mw")
        return self


def _build_where(options: PowerPlantSearchInput) -> str:
    clauses: list[str] = []
    if options.plant_name:
        token = _sql_quote(options.plant_name).upper()
        clauses.append(f"UPPER(Plant_Name) LIKE '%{token}%'")
    if options.utility_name:
        token = _sql_quote(options.utility_name).upper()
        clauses.append(f"UPPER(Utility_Na) LIKE '%{token}%'")
    if options.state:
        clauses.append(f"State = '{_sql_quote(options.state)}'")
    if options.county:
        token = _sql_quote(options.county).upper()
        clauses.append(f"UPPER(County) LIKE '%{token}%'")
    if options.city:
        token = _sql_quote(options.city).upper()
        clauses.append(f"UPPER(City) LIKE '%{token}%'")
    if options.fuel_source:
        clauses.append(f"LOWER(PrimSource) = '{_sql_quote(options.fuel_source)}'")
    if options.min_capacity_mw is not None:
        clauses.append(f"Total_MW >= {options.min_capacity_mw}")
    if options.max_capacity_mw is not None:
        clauses.append(f"Total_MW <= {options.max_capacity_mw}")
    return " AND ".join(clauses) if clauses else "1=1"


def _order_by(sort: SortOrder) -> str:
    if sort == "capacity_asc":
        return "Total_MW ASC, Plant_Name ASC"
    if sort == "name":
        return "Plant_Name ASC, Plant_Code ASC"
    return "Total_MW DESC, Plant_Name ASC"


def _format_plant(attrs: dict[str, Any]) -> dict[str, JsonValue]:
    plant_code = _as_int(attrs.get("Plant_Code"))
    utility_id = _as_int(attrs.get("Utility_ID"))
    state_name = _clean(attrs.get("State"))
    state_code = _STATE_NAME_TO_CODE.get(state_name.casefold()) if state_name else None
    zip_raw = _as_int(attrs.get("Zip"))
    zip_code = f"{zip_raw:05d}" if zip_raw and zip_raw > 0 else None
    fuel_breakdown: dict[str, JsonValue] = {}
    for field, label in _FUEL_MW_FIELDS:
        mw = _as_float(attrs.get(field))
        if mw is not None and mw > 0:
            fuel_breakdown[label] = round(mw, 2)
    install_mw = _as_float(attrs.get("Install_MW"))
    total_mw = _as_float(attrs.get("Total_MW"))
    lat = _as_float(attrs.get("Latitude"))
    lon = _as_float(attrs.get("Longitude"))
    if lat is not None and not (-90.0 <= lat <= 90.0):
        lat = None
    if lon is not None and not (-180.0 <= lon <= 180.0):
        lon = None
    record: dict[str, JsonValue] = {
        "plant_code": plant_code,
        "plant_name": _clean(attrs.get("Plant_Name")),
        "utility_id": utility_id,
        "utility_name": _clean(attrs.get("Utility_Na")),
        "sector": _clean(attrs.get("sector_nam")),
        "primary_fuel": _clean(attrs.get("PrimSource")),
        "technology": _clean(attrs.get("tech_desc")),
        "source_description": _clean(attrs.get("source_des")),
        "nameplate_capacity_mw": round(install_mw, 2) if install_mw is not None else None,
        "net_capacity_mw": round(total_mw, 2) if total_mw is not None else None,
        "fuel_breakdown_mw": fuel_breakdown or None,
        "address": _clean(attrs.get("Street_Add")),
        "city": _clean(attrs.get("City")),
        "county": _clean(attrs.get("County")),
        "state": state_name,
        "state_code": state_code,
        "zip_code": zip_code,
        "latitude": round(lat, 6) if lat is not None else None,
        "longitude": round(lon, 6) if lon is not None else None,
        "data_source": _clean(attrs.get("Source")),
        "period": _clean(attrs.get("Period")),
    }
    return {k: v for k, v in record.items() if v is not None}


class USPowerPlantsAdapter(SourceAdapter):
    provider_id = "us-power-plants"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US Electric Power Plants (EIA)",
            description=(
                "Operable US electric power plants from EIA-860, EIA-860M and EIA-923, with "
                "plant name, operator utility, primary fuel source, nameplate and net summer "
                "capacity in megawatts, technology, city, county, state and coordinates."
            ),
            homepage=HOMEPAGE,
            license="U.S. Government public domain data (U.S. Energy Information Administration).",
            attribution="U.S. Energy Information Administration (EIA-860 / EIA-860M / EIA-923)",
            capabilities=(
                CapabilityDescriptor(
                    id="plants.search",
                    summary=(
                        "Search operable US electric power plants by plant name, operating "
                        "utility, state, county, city, fuel source or megawatt capacity."
                    ),
                    input_model=PowerPlantSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"plants.search"}

    async def _query(self, params: dict[str, str | int]) -> tuple[dict[str, Any], str]:
        result = await self._http.get(
            QUERY_URL,
            allowed_hosts=_ALLOWED_HOSTS,
            params=params,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.provider_id)
        body = result.json()
        if not isinstance(body, dict) or "error" in body:
            raise UpstreamError(
                "EIA Power Plants FeatureServer refused the query or returned an unreadable reply"
            )
        return cast(dict[str, Any], body), result.url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "plants.search" or not isinstance(options, PowerPlantSearchInput):
            raise UpstreamError(f"Unsupported capability: {capability_id}")

        where = _build_where(options)
        page_params: dict[str, str | int] = {
            "f": "json",
            "where": where,
            "outFields": _OUT_FIELDS,
            "returnGeometry": "false",
            "orderByFields": _order_by(options.sort),
            "resultRecordCount": options.limit,
            "resultOffset": options.offset,
        }
        count_params: dict[str, str | int] = {
            "f": "json",
            "where": where,
            "returnCountOnly": "true",
        }
        (page_body, page_url), (count_body, _) = await asyncio.gather(
            self._query(page_params),
            self._query(count_params),
        )
        features = page_body.get("features")
        if not isinstance(features, list) or not all(
            isinstance(item, dict) and isinstance(item.get("attributes"), dict)
            for item in features
        ):
            raise UpstreamError("EIA Power Plants FeatureServer did not return feature records")
        raw_total = count_body.get("count")
        if not isinstance(raw_total, int) or raw_total < 0:
            raise UpstreamError("EIA Power Plants FeatureServer did not return a valid count")

        plants = [_format_plant(item["attributes"]) for item in features]
        end = options.offset + len(plants)
        next_cursor = str(end) if end < raw_total and len(plants) > 0 else None

        primitives: list[Primitive] = []
        for idx, plant in enumerate(plants):
            code = plant.get("plant_code")
            name = str(plant.get("plant_name") or f"Plant {code or idx}")
            utility = plant.get("utility_name")
            fuel = plant.get("primary_fuel")
            mw = plant.get("net_capacity_mw") or plant.get("nameplate_capacity_mw")
            parts = [p for p in (str(fuel) if fuel else None, f"{mw} MW" if mw else None) if p]
            if utility:
                parts.append(str(utility))
            addr_bits = [
                str(plant[k])
                for k in ("address", "city", "state_code", "zip_code")
                if plant.get(k)
            ]
            lat_val = plant.get("latitude")
            lon_val = plant.get("longitude")
            primitives.append(
                Place(
                    id=f"{self.provider_id}:plant:{code if code is not None else idx}",
                    provider=self.provider_id,
                    title=name,
                    name=name,
                    latitude=float(lat_val) if isinstance(lat_val, (int, float)) else None,
                    longitude=float(lon_val) if isinstance(lon_val, (int, float)) else None,
                    address=", ".join(addr_bits) if addr_bits else None,
                    place_type=str(fuel) if fuel else "power plant",
                    url=HOMEPAGE,
                    summary=" — ".join(parts) if parts else None,
                    identifiers={"eia_plant_code": str(code)} if code is not None else {},
                    attributes=plant,
                )
            )

        return AdapterResult(
            data={
                "plants": cast(JsonValue, plants),
                "total": raw_total,
                "returned": len(plants),
                "offset": options.offset,
                "note": (
                    "Operable US electric power plants from EIA-860, EIA-860M and EIA-923. "
                    "net_capacity_mw is summer generating capacity; nameplate_capacity_mw is "
                    "installed nameplate capacity. Annual plant-level MWh generation is not in "
                    "this layer; utility-level annual generation is in electric-utilities."
                ),
            },
            source_urls=[page_url, HOMEPAGE],
            page=Page(total=raw_total, next_cursor=next_cursor),
            primitives=primitives,
            license="U.S. Government public domain data (U.S. Energy Information Administration).",
            attribution="U.S. Energy Information Administration (EIA-860 / EIA-860M / EIA-923)",
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    del settings
    return [USPowerPlantsAdapter(http)]
