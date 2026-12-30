"""City of Seattle sold fleet equipment: completed resale prices by make, model and year.

Provider `fleet-sales` reads the City of Seattle "Sold Fleet Equipment" dataset
(Socrata `y6ef-jf2w`, public domain) and returns one record per completed sale with a
positive sale price, including the published VIN and equipment ID. It does not return
asking prices, retail condition, a valuation or a forecast: every price is what the
City's surplus channel recorded for one unit on one date.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

HOST = "cos-data.seattle.gov"
DATASET_ID = "y6ef-jf2w"
RESOURCE_URL = f"https://{HOST}/resource/{DATASET_ID}.json"
METADATA_URL = f"https://{HOST}/api/views/{DATASET_ID}.json"
PUBLISHER = "City of Seattle, Department of Finance and Administrative Services"
ATTRIBUTION = "City of Seattle"
LICENSE = "Public Domain (City of Seattle open data, Socrata license id PUBLIC_DOMAIN)"
CRAWL_DELAY_SECONDS = 0.0
MAX_OFFSET = 10_000
_CENTS = Decimal("0.01")
_COLUMNS = (
    "equip_id",
    "vin",
    "year",
    "make",
    "model",
    "description",
    "equipment_type",
    "system_group",
    "asset_weight_category",
    "fuel_type",
    "dept",
    "sale_price",
    "sale_date",
    "sold_by",
)
_FILTER_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9 ._/&+()-]*$"

CAVEATS = (
    "Seattle fleet equipment only; Seattle City Light equipment is not in this dataset.",
    "The publisher describes the window as the current and previous three years, but rows "
    "dated back to 2019-01-12 were present on 2026-12-13. Sale dates, not the stated "
    "window, are the scope of every returned row.",
    "sale_price is the amount the publisher recorded for the sale. It does not say whether "
    "buyer fees, taxes or seller costs are included. It is not an asking price.",
    "Rows with a zero or missing sale price are excluded. The publisher does not say "
    "whether they were unsold, transferred or withdrawn.",
    "make is the City's four-letter manufacturer code (FORD, TOYT, CHEV), not a brand name, "
    "and model is the City's model code.",
    "Each unit was a City-owned fleet vehicle sold at government surplus: heavy municipal use "
    "and no condition, mileage or option data is published. Do not read a price as the "
    "retail value of a comparable unit.",
    "sale_date is a calendar date; the publisher stores a floating midnight timestamp with no "
    "time zone and no time of day.",
)


class FleetSalesOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    make: str | None = Field(
        default=None,
        min_length=1,
        max_length=40,
        pattern=_FILTER_PATTERN,
        description="Exact City manufacturer code, case-insensitive, e.g. FORD, TOYT, CHEV",
    )
    model: str | None = Field(
        default=None,
        min_length=1,
        max_length=40,
        pattern=_FILTER_PATTERN,
        description="Exact City model code, case-insensitive, e.g. F150, TRANSCT",
    )
    year: int | None = Field(
        default=None, ge=1900, le=2100, description="Exact year of manufacture"
    )
    sold_from: date | None = Field(
        default=None,
        ge=date(1900, 1, 1),
        le=date(2100, 12, 31),
        description="Earliest sale date, inclusive (YYYY-MM-DD)",
    )
    sold_to: date | None = Field(
        default=None,
        ge=date(1900, 1, 1),
        le=date(2100, 12, 31),
        description="Latest sale date, inclusive (YYYY-MM-DD)",
    )
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET)

    @model_validator(mode="after")
    def check_filters(self) -> FleetSalesOptions:
        if all(
            value is None
            for value in (self.make, self.model, self.year, self.sold_from, self.sold_to)
        ):
            raise ValueError("Give at least one of make, model, year, sold_from or sold_to")
        if self.sold_from and self.sold_to and self.sold_from > self.sold_to:
            raise ValueError("sold_from must not be after sold_to")
        return self


def _literal(value: str) -> str:
    """SoQL string literal; the input pattern already excludes quotes."""
    if "'" in value or "\\" in value:
        raise ValueError("Filter contains a character that cannot appear in a literal")
    return f"'{value}'"


def _where(options: FleetSalesOptions) -> str:
    clauses = ["sale_price > 0", "equip_id is not null"]
    if options.make is not None:
        clauses.append(f"upper(make) = upper({_literal(options.make)})")
    if options.model is not None:
        clauses.append(f"upper(model) = upper({_literal(options.model)})")
    if options.year is not None:
        clauses.append(f"year = {options.year}")
    if options.sold_from is not None:
        clauses.append(f"sale_date >= '{options.sold_from.isoformat()}T00:00:00'")
    if options.sold_to is not None:
        clauses.append(
            f"sale_date < '{(options.sold_to + timedelta(days=1)).isoformat()}T00:00:00'"
        )
    return " and ".join(clauses)


def _text(row: dict[str, JsonValue], key: str) -> str | None:
    value = row.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise UpstreamError(f"Fleet sale field {key} is not text")
    cleaned = " ".join(value.split())
    return cleaned or None


def _price(row: dict[str, JsonValue]) -> Decimal:
    raw = row.get("sale_price")
    if not isinstance(raw, (str, int, float)) or isinstance(raw, bool):
        raise UpstreamError("Fleet sale row has no sale price")
    try:
        exact = Decimal(str(raw))
    except InvalidOperation as exc:
        raise UpstreamError("Fleet sale price is not a number") from exc
    cents = exact.quantize(_CENTS)
    # The portal serialises some prices with float noise (3507.9900000000002). Anything
    # further from a whole cent than that noise is a different amount, not noise.
    if abs(exact - cents) > Decimal("0.000001"):
        raise UpstreamError("Fleet sale price has sub-cent precision")
    if cents <= 0:
        raise UpstreamError("Fleet sale row has a non-positive sale price")
    return cents


def _sale_date(row: dict[str, JsonValue]) -> date:
    raw = row.get("sale_date")
    if not isinstance(raw, str):
        raise UpstreamError("Fleet sale row has no sale date")
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError as exc:
        raise UpstreamError("Fleet sale date is not an ISO timestamp") from exc


def _year(row: dict[str, JsonValue]) -> int | None:
    raw = row.get("year")
    if raw is None:
        return None
    try:
        return int(Decimal(str(raw)))
    except (InvalidOperation, ValueError) as exc:
        raise UpstreamError("Fleet sale year is not a number") from exc


def _record(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    equipment_id = _text(row, "equip_id")
    if equipment_id is None:
        raise UpstreamError("Fleet sale row has no equipment ID")
    sold_on = _sale_date(row)
    price = _price(row)
    sale_id = f"{equipment_id}:{sold_on.isoformat()}"
    return {
        "sale_id": sale_id,
        "equipment_id": equipment_id,
        "vin": _text(row, "vin"),
        "model_year": _year(row),
        "make": _text(row, "make"),
        "model": _text(row, "model"),
        "description": _text(row, "description"),
        "equipment_type": _text(row, "equipment_type"),
        "system_group": _text(row, "system_group"),
        "weight_category": _text(row, "asset_weight_category"),
        "fuel_type": _text(row, "fuel_type"),
        "previous_department": _text(row, "dept"),
        "sale_date": sold_on.isoformat(),
        "sale_price_usd": format(price, "f"),
        "sale_price_cents": int(price * 100),
        "price_kind": "completed_sale_price",
        "sold_by": _text(row, "sold_by"),
        "record_url": f"{RESOURCE_URL}?equip_id={equipment_id}",
    }


def _primitive(provider: str, record: dict[str, JsonValue]) -> Primitive:
    sold_on = date.fromisoformat(cast(str, record["sale_date"]))
    price = cast(str, record["sale_price_usd"])
    label = " ".join(
        str(part)
        for part in (record["model_year"], record["make"], record["model"])
        if part is not None
    )
    identifiers: dict[str, str] = {"seattle_equipment_id": cast(str, record["equipment_id"])}
    if isinstance(record.get("vin"), str) and record["vin"]:
        identifiers["vin"] = cast(str, record["vin"])
    return Observation(
        id=f"{provider}:{record['sale_id']}",
        provider=provider,
        title=f"{label} sold {sold_on.isoformat()} for ${price}",
        summary=cast("str | None", record["description"]),
        url=cast(str, record["record_url"]),
        identifiers=identifiers,
        metric="completed_sale_price",
        value=float(price),
        unit="USD",
        observed_at=datetime(sold_on.year, sold_on.month, sold_on.day, tzinfo=UTC),
        dimensions={
            key: record[key]
            for key in (
                "model_year",
                "make",
                "model",
                "equipment_type",
                "sold_by",
                "previous_department",
            )
            if record[key] is not None
        },
    )


class FleetSalesAdapter(SourceAdapter):
    provider_id = "fleet-sales"

    def __init__(self, http: HttpGateway, *, min_interval_seconds: float = CRAWL_DELAY_SECONDS):
        self._http = http
        self._min_interval = min_interval_seconds
        self._spacing_lock = asyncio.Lock()
        self._last_request_at: float | None = None
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Seattle sold fleet equipment",
            description=(
                "Completed resale prices of City of Seattle fleet vehicles and equipment "
                "sold at surplus, by exact make code, model code and year of manufacture "
                "and/or sale date range. Excludes Seattle City Light. Positive recorded "
                "sale prices only: no asking prices, condition, valuation or forecast."
            ),
            homepage=f"https://{HOST}/d/{DATASET_ID}",
            license=LICENSE,
            attribution=ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="equipment-sales.search",
                    summary=(
                        "Sold Seattle fleet units for an exact make and/or model code, year "
                        "of manufacture and/or sale date range, newest sale first, with "
                        "limit and offset paging."
                    ),
                    input_model=FleetSalesOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"equipment-sales.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "equipment-sales.search" and isinstance(options, FleetSalesOptions):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _paced_get(
        self, url: str, params: dict[str, str | int] | None = None
    ) -> tuple[str, JsonValue]:
        async with self._spacing_lock:
            if self._last_request_at is not None:
                wait = self._last_request_at + self._min_interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
            try:
                result = await self._http.get(url, allowed_hosts=(HOST,), params=params)
            finally:
                self._last_request_at = time.monotonic()
        ensure_success(result, provider=self.provider_id)
        return result.url, result.json()

    async def _dataset_updated_at(self) -> tuple[str, date]:
        url, payload = await self._paced_get(METADATA_URL)
        view = as_object(payload, context="Seattle dataset metadata")
        if view.get("id") != DATASET_ID:
            raise UpstreamError("Seattle metadata describes a different dataset")
        if view.get("licenseId") != "PUBLIC_DOMAIN":
            raise UpstreamError(
                "Seattle fleet dataset is no longer marked public domain; "
                "check the publisher terms before reuse"
            )
        updated = view.get("rowsUpdatedAt")
        if isinstance(updated, bool) or not isinstance(updated, int):
            raise UpstreamError("Seattle metadata has no rowsUpdatedAt")
        return url, datetime.fromtimestamp(updated, tz=UTC).date()

    async def _search(self, options: FleetSalesOptions) -> AdapterResult:
        metadata_url, updated_on = await self._dataset_updated_at()
        data_url, payload = await self._paced_get(
            RESOURCE_URL,
            {
                "$select": ",".join(_COLUMNS),
                "$where": _where(options),
                "$order": "sale_date DESC, equip_id ASC, :id ASC",
                "$limit": options.limit + 1,
                "$offset": options.offset,
            },
        )
        rows = [as_object(row, context="Seattle fleet sale") for row in as_list(payload)]
        has_more = len(rows) > options.limit
        records = [_record(row) for row in rows[: options.limit]]
        ids = [cast(str, record["sale_id"]) for record in records]
        if len(set(ids)) != len(ids):
            raise UpstreamError("Seattle fleet sales returned a repeated sale identity")
        next_offset = options.offset + options.limit
        return AdapterResult(
            data={
                "query": options.model_dump(mode="json", exclude_none=True),
                "count": len(records),
                "has_more": has_more,
                "records": list(records),
                "source": {
                    "dataset_id": DATASET_ID,
                    "publisher": PUBLISHER,
                    "dataset_updated_at": updated_on.isoformat(),
                    "data_url": data_url,
                    "metadata_url": metadata_url,
                    "license": LICENSE,
                    "attribution": ATTRIBUTION,
                },
                "scope": list(CAVEATS),
            },
            source_urls=[data_url, metadata_url],
            page=Page(
                next_cursor=str(next_offset) if has_more and next_offset <= MAX_OFFSET else None
            ),
            primitives=[_primitive(self.provider_id, record) for record in records],
            license=LICENSE,
            attribution=ATTRIBUTION,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [FleetSalesAdapter(http)]
