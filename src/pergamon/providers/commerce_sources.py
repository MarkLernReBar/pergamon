"""Commerce: Open Prices, Open Beauty Facts, CPSC recalls,
HM Land Registry price paid data, and Eurostat HICP cost-of-living statistics.

All sources are keyless and public. Every list capability returns one shared
record shape plus typed primitives, so callers can merge providers on
`identifiers` and count on `data.count` matching the primitive count.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from itertools import product
from typing import cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    int_value,
    number_value,
    parse_datetime,
    primitive_id,
    text_value,
)
from pergamon.primitives import Event, Observation, Primitive, Product
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int, unread_note

PRICES_HOSTS = ("prices.openfoodfacts.org",)
BEAUTY_HOSTS = ("world.openbeautyfacts.org",)
CPSC_HOSTS = ("www.saferproducts.gov",)
LANDREG_HOSTS = ("landregistry.data.gov.uk",)
EUROSTAT_HOSTS = ("ec.europa.eu",)


def _records(rows: list[JsonValue]) -> list[dict[str, JsonValue]]:
    return [row for row in rows if isinstance(row, dict)]


def _text(item: dict[str, JsonValue] | None, *keys: str) -> str | None:
    if item is None:
        return None
    for key in keys:
        value = text_value(item.get(key))
        if value:
            return value
    return None


# ------------------------------------------------------------------ Open Prices


class PriceSearchOptions(BaseModel, extra="forbid"):
    product_code: str | None = Field(default=None, pattern=r"^\d{8,14}$")
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    page: int = Field(default=1, ge=1, le=1_000)
    page_size: int = Field(default=20, ge=1, le=50)

    @model_validator(mode="after")
    def _needs_filter(self) -> PriceSearchOptions:
        if self.product_code is None and self.country is None:
            raise ValueError("provide product_code or country to bound the search")
        return self


class OpenPricesAdapter(SourceAdapter):
    provider_id = "open-prices"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Prices",
            description="Crowdsourced retail price proofs for barcoded products.",
            homepage="https://prices.openfoodfacts.org",
            license="ODbL (Open Prices / Open Food Facts)",
            attribution="Open Prices contributors",
            capabilities=(
                CapabilityDescriptor(
                    id="prices.search",
                    summary="Search product retail prices by product code or country.",
                    input_model=PriceSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"prices.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "prices.search":
            return await self._search(cast(PriceSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: PriceSearchOptions) -> AdapterResult:
        params: dict[str, str | int | None] = {
            "page": options.page,
            "page_size": options.page_size,
        }
        if options.product_code:
            params["product_code"] = options.product_code
        if options.country:
            params["country"] = options.country.upper()
        result = await self._http.get(
            "https://prices.openfoodfacts.org/api/v1/prices",
            allowed_hosts=PRICES_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Open Prices response")
        rows = as_list(payload.get("items"), context="Open Prices items")
        records = [record for row in _records(rows) if (record := _price_record(row)) is not None]
        total = optional_int(payload.get("count"))
        next_cursor = None
        if total is not None and options.page * options.page_size < total:
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={
                "records": records,
                "count": len(records),
                **unread_note(len(rows) - len(records), len(rows), context="Open Prices"),
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            license="ODbL",
            attribution="Open Prices contributors",
            primitives=_price_primitives(records),
        )

def _sub_dict(value: JsonValue | None) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}


def _price_record(row: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    price_id = int_value(row.get("id"))
    price = number_value(row.get("price"))
    if price_id is None or price is None:
        return None
    product = _sub_dict(row.get("product"))
    location = _sub_dict(row.get("location"))
    return {
        "id": price_id,
        "product_code": _text(product, "code"),
        "product_name": _text(product, "product_name"),
        "brand": _text(product, "brands"),
        "price": price,
        "currency": _text(row, "currency"),
        "price_type": _text(row, "type"),
        "store": _text(location, "osm_name"),
        "country": _text(location, "osm_address_country_code"),
        "recorded_at": _text(row, "created"),
        "record_url": f"https://prices.openfoodfacts.org/price/{price_id}",
    }


def _price_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        code = record.get("product_code") or record.get("id")
        name = record.get("product_name") or f"Product {record.get('product_code')}"
        recorded = parse_datetime(record.get("recorded_at"))
        primitives.append(
            Observation(
                id=primitive_id("open-prices", "price", record.get("id")),
                provider="open-prices",
                title=str(name),
                metric="retail_price",
                value=record.get("price"),
                unit=record.get("currency"),
                observed_at=recorded,
                dimensions={
                    "product_code": str(record.get("product_code") or ""),
                    "store": str(record.get("store") or ""),
                    "country": str(record.get("country") or ""),
                },
                url=str(record.get("record_url")) if record.get("record_url") else None,
                identifiers={"product_code": str(code)},
                attributes=dict(record),
            )
        )
    return primitives


# ----------------------------------------------------------- Open Beauty Facts


class BeautyProductOptions(BaseModel, extra="forbid"):
    barcode: str = Field(pattern=r"^\d{8,14}$")


class OpenBeautyFactsAdapter(SourceAdapter):
    provider_id = "openbeautyfacts"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Beauty Facts",
            description="Open database of cosmetics and personal-care products by barcode.",
            homepage="https://world.openbeautyfacts.org",
            license="ODbL (Open Beauty Facts)",
            attribution="Open Beauty Facts contributors",
            capabilities=(
                CapabilityDescriptor(
                    id="products.get",
                    summary="Get one cosmetic product by barcode.",
                    input_model=BeautyProductOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"products.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "products.get":
            return await self._get(cast(BeautyProductOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _get(self, options: BeautyProductOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://world.openbeautyfacts.org/api/v2/product/{options.barcode}.json",
            allowed_hosts=BEAUTY_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Product not found: {options.barcode}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Open Beauty Facts response")
        if payload.get("status") == 0:
            raise ResourceNotFound(f"Product not found: {options.barcode}")
        product = as_object(payload.get("product"), context="Open Beauty Facts product")
        if not product:
            raise UpstreamError("Open Beauty Facts sent an empty product")
        record = _beauty_record(product, options.barcode)
        return AdapterResult(
            data={"product": record, "count": 1},
            source_urls=[result.url],
            license="ODbL",
            attribution="Open Beauty Facts contributors",
            primitives=[_beauty_primitive(record)],
        )


def _beauty_record(product: dict[str, JsonValue], barcode: str) -> dict[str, JsonValue]:
    return {
        "barcode": _text(product, "code") or barcode,
        "ingredients_text": _text(product, "ingredients_text_en", "ingredients_text"),
        "name": _text(product, "product_name", "product_name_en", "generic_name"),
        "brand": _text(product, "brands"),
        "brand_owner": _text(product, "brand_owner"),
        "quantity": _text(product, "quantity"),
        "categories": _text(product, "categories"),
        "image_url": _text(product, "image_front_url", "image_url"),
        "record_url": f"https://world.openbeautyfacts.org/product/{barcode}",
    }


def _beauty_primitive(record: dict[str, JsonValue]) -> Primitive:
    name = str(record.get("name") or f"Cosmetic {record.get('barcode')}")
    return Product(
        id=primitive_id("openbeautyfacts", record.get("barcode")),
        provider="openbeautyfacts",
        title=name,
        name=name,
        brand=record.get("brand"),
        url=str(record.get("record_url")) if record.get("record_url") else None,
        identifiers={"barcode": str(record.get("barcode"))},
        attributes=dict(record),
    )


# ---------------------------------------------------------------- CPSC recalls


class RecallDateOptions(BaseModel, extra="forbid"):
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def _bounded_range(self) -> RecallDateOptions:
        if self.end_date < self.start_date:
            raise ValueError("end_date must not precede start_date")
        if (self.end_date - self.start_date).days > 183:
            raise ValueError("date range must be 183 days or less")
        return self


class CpscAdapter(SourceAdapter):
    provider_id = "cpsc"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CPSC Recalls",
            description="US Consumer Product Safety Commission consumer product recalls.",
            homepage="https://www.saferproducts.gov",
            license="U.S. Government work in the public domain",
            attribution="U.S. Consumer Product Safety Commission",
            capabilities=(
                CapabilityDescriptor(
                    id="recalls.search",
                    summary="Search consumer product recalls by recall date range.",
                    input_model=RecallDateOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"recalls.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "recalls.search":
            return await self._search(cast(RecallDateOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: RecallDateOptions) -> AdapterResult:
        result = await self._http.get(
            "https://www.saferproducts.gov/RestWebServices/Recall",
            allowed_hosts=CPSC_HOSTS,
            params={
                "format": "json",
                "RecallDateStart": options.start_date.isoformat(),
                "RecallDateEnd": options.end_date.isoformat(),
            },
        )
        ensure_success(result, provider=self.provider_id)
        rows = as_list(result.json(), context="CPSC recalls")
        records = [record for row in _records(rows) if (record := _cpsc_record(row)) is not None]
        return AdapterResult(
            data={
                "records": records,
                "count": len(records),
                **unread_note(len(rows) - len(records), len(rows), context="CPSC recalls"),
            },
            source_urls=[result.url],
            license="U.S. Government work in the public domain",
            attribution="U.S. Consumer Product Safety Commission",
            primitives=_cpsc_primitives(records),
        )


def _names(item: JsonValue, key: str) -> list[JsonValue]:
    if not isinstance(item, list):
        return []
    return [
        value
        for entry in item
        if isinstance(entry, dict) and (value := text_value(entry.get(key)))
    ]


_ROLES = {
    "Importers": "importer",
    "Manufacturers": "manufacturer",
    "Distributors": "distributor",
    "Retailers": "retailer",
}


def _units(text: str) -> int | None:
    """The number of units, when the text holds one number and nothing that changes it."""
    found = re.fullmatch(
        r"(?i)(?:about |approximately )?(\d{1,3}(?:,\d{3})+|\d+)( million)?( units)?\.?", text
    ) or re.fullmatch(r"(?i)(?:about |approximately )?(\d+\.\d+)( million)( units)?\.?", text)
    if not found:
        return None
    number = float(found[1].replace(",", ""))
    return round(number * 1_000_000) if found[2] else int(number)


def _recalled(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """How many units, as printed. A recall of several products can print a text for each."""
    products = _records(_list(row.get("Products")))
    whole = _text(row, "NumberOfUnits")
    printed = [(_text(product, "Name"), _text(product, "NumberOfUnits")) for product in products]
    text = whole or (printed[0][1] if len(printed) == 1 else None)
    return {
        "units_as_printed": text,
        "units": _units(text) if text else None,
        "units_by_product": [
            {
                "product": name,
                "units_as_printed": units,
                "units": _units(units) if units else None,
            }
            for name, units in printed
        ]
        if len(printed) > (0 if whole else 1) and any(units for _, units in printed)
        else [],
    }


def _firms(row: dict[str, JsonValue]) -> list[JsonValue]:
    """Every company that the recall names, with its role."""
    named = dict.fromkeys(
        (str(name), role) for key, role in _ROLES.items() for name in _names(row.get(key), "Name")
    )
    return [{"name": name, "role": role} for name, role in named]


def _list(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _cpsc_record(row: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    recall_id = int_value(row.get("RecallID"))
    if recall_id is None:
        return None
    description = _text(row, "Description") or ""
    title = _text(row, "Title") or (description[:120] or f"Recall {row.get('RecallNumber')}")
    firms = _firms(row)
    # Retailers are often printed as a sentence about where the product was sold.
    companies = _names(row.get("Companies"), "Name") or [
        *dict.fromkeys(
            str(firm["name"])
            for firm in firms
            if isinstance(firm, dict) and firm["role"] != "retailer"
        )
    ]
    return {
        "id": recall_id,
        "recall_number": _text(row, "RecallNumber"),
        "title": title,
        "recall_date": _text(row, "RecallDate"),
        "last_published": _text(row, "LastPublishDate"),
        "description": description,
        "url": _text(row, "URL"),
        "companies": companies,
        "firms": firms,
        **_recalled(row),
        "hazards": _names(row.get("Hazards"), "Name"),
        "products": _names(row.get("Products"), "Name"),
    }


def _cpsc_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        companies = record.get("companies")
        # With roles, the record does not say which of the firms runs the recall.
        alone = isinstance(companies, list) and companies and not record["firms"]
        organizer = str(companies[0]) if alone else None  # type: ignore[index]
        primitives.append(
            Event(
                id=primitive_id("cpsc", "recall", record.get("id")),
                provider="cpsc",
                title=str(record.get("title") or "Consumer product recall"),
                name=str(record.get("title") or "Consumer product recall"),
                start_at=parse_datetime(record.get("recall_date")),
                organizer=organizer,
                summary=str(record.get("description")) if record.get("description") else None,
                url=str(record.get("url")) if record.get("url") else None,
                identifiers={"recall_number": str(record.get("recall_number") or record["id"])},
                labels=list(record.get("hazards", [])),  # type: ignore[arg-type]
                attributes=dict(record),
            )
        )
    return primitives


# ---------------------------------------------- HM Land Registry price paid data


class HousePriceOptions(BaseModel, extra="forbid"):
    postcode: str = Field(
        pattern=r"^[A-Za-z]{1,2}[0-9][A-Za-z0-9]? ?[0-9][A-Za-z]{2}$"
    )
    limit: int = Field(default=10, ge=1, le=25)

    @model_validator(mode="after")
    def _upper(self) -> HousePriceOptions:
        self.postcode = self.postcode.upper()
        return self


_SPARQL_PREFIXES = (
    "PREFIX ppi: <http://landregistry.data.gov.uk/def/ppi/> "
    "PREFIX lrcommon: <http://landregistry.data.gov.uk/def/common/> "
)
_SPARQL_TEMPLATE = (
    "SELECT ?date ?price ?paon ?street ?town ?ptype ?newbuild WHERE { "
    "?t a ppi:TransactionRecord ; "
    "ppi:transactionDate ?date ; "
    "ppi:pricePaid ?price ; "
    "ppi:propertyAddress ?a . "
    "?a lrcommon:postcode '{postcode}' ; "
    "lrcommon:paon ?paon ; "
    "lrcommon:street ?street ; "
    "lrcommon:town ?town . "
    "OPTIONAL { ?t ppi:propertyType ?ptype } "
    "OPTIONAL { ?t ppi:newBuild ?newbuild } "
    "} LIMIT {limit}"
)

_PROPERTY_TYPES = {
    "detached": "detached",
    "semi-detached": "semi-detached",
    "terraced": "terraced",
    "flat-maisonette": "flat",
    "otherPropertyType": "other",
}


class UkLandRegistryAdapter(SourceAdapter):
    provider_id = "uk-land-registry"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="HM Land Registry Price Paid Data",
            description="Recorded sale prices for England and Wales residential property.",
            homepage="https://landregistry.data.gov.uk",
            license="Open Government Licence v3.0 (HM Land Registry)",
            attribution="HM Land Registry Price Paid Data",
            capabilities=(
                CapabilityDescriptor(
                    id="house_prices.search",
                    summary="Search recorded property sale prices by postcode.",
                    input_model=HousePriceOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"house_prices.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "house_prices.search":
            return await self._search(cast(HousePriceOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: HousePriceOptions) -> AdapterResult:
        query = (
            _SPARQL_PREFIXES
            + _SPARQL_TEMPLATE.replace("{postcode}", options.postcode)
            .replace("{limit}", str(options.limit))
        )
        result = await self._http.get(
            "https://landregistry.data.gov.uk/landregistry/query",
            allowed_hosts=LANDREG_HOSTS,
            params={"query": query, "format": "json"},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Land Registry response")
        results = as_object(payload.get("results"), context="Land Registry results")
        bindings = as_list(results.get("bindings"), context="Land Registry bindings")
        records = [
            record
            for row in bindings
            if isinstance(row, dict) and (record := _landreg_record(row)) is not None
        ]
        return AdapterResult(
            data={
                "postcode": options.postcode,
                "records": records,
                "count": len(records),
                **unread_note(len(bindings) - len(records), len(bindings), context="Land Registry"),
            },
            source_urls=[result.url],
            license="Open Government Licence v3.0 (HM Land Registry)",
            attribution="HM Land Registry Price Paid Data",
            primitives=_landreg_primitives(records, options.postcode),
        )


def _binding_value(binding: dict[str, JsonValue], name: str) -> JsonValue | None:
    field = binding.get(name)
    if isinstance(field, dict):
        return field.get("value")
    return None


def _landreg_record(binding: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    price = number_value(_binding_value(binding, "price"))
    date_text = text_value(_binding_value(binding, "date"))
    if price is None or not date_text:
        return None
    ptype = _binding_value(binding, "ptype")
    type_key = str(ptype).rsplit("/", 1)[-1] if ptype else ""
    paon = text_value(_binding_value(binding, "paon"))
    street = text_value(_binding_value(binding, "street"))
    town = text_value(_binding_value(binding, "town"))
    address = ", ".join(part for part in (paon, street, town) if part) or None
    return {
        "transaction_id": str(_binding_value(binding, "date")) + "-" + str(paon or street or ""),
        "price": price,
        "currency": "GBP",
        "transaction_date": date_text,
        "address": address,
        "property_number": paon,
        "street": street,
        "town": town,
        "property_type": _PROPERTY_TYPES.get(type_key, type_key or None),
    }


def _landreg_primitives(records: list[dict[str, JsonValue]], postcode: str) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        observed = parse_datetime(record.get("transaction_date"))
        primitives.append(
            Observation(
                id=primitive_id(
                    "uk-land-registry",
                    "sale",
                    postcode,
                    record.get("transaction_date"),
                    record.get("property_number"),
                ),
                provider="uk-land-registry",
                title=f"Sale at {record.get('address') or postcode}",
                metric="price_paid",
                value=record.get("price"),
                unit="GBP",
                observed_at=observed,
                dimensions={
                    "postcode": postcode,
                    "property_type": str(record.get("property_type") or ""),
                    "town": str(record.get("town") or ""),
                },
                identifiers={"transaction": str(record.get("transaction_id"))},
                attributes=dict(record),
            )
        )
    return primitives


# ----------------------------------------------------------- Eurostat HICP


class CostOfLivingOptions(BaseModel, extra="forbid"):
    countries: list[str] = Field(min_length=1, max_length=10)
    year: int = Field(ge=2000, le=2030)
    coicop: str = Field(default="CP00", pattern=r"^[A-Z0-9_]{2,8}$")

    @model_validator(mode="after")
    def _normalize(self) -> CostOfLivingOptions:
        self.countries = [code.upper() for code in self.countries]
        if len(set(self.countries)) != len(self.countries):
            raise ValueError("countries must be unique")
        if any(len(code) not in (2, 3) for code in self.countries):
            raise ValueError("each country code must be 2-3 characters")
        return self


class InflationAdapter(SourceAdapter):
    provider_id = "eurostat"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Eurostat HICP",
            description="Harmonised cost-of-living inflation statistics for European countries.",
            homepage="https://ec.europa.eu/eurostat",
            license="CC BY 4.0 (Eurostat)",
            attribution="Eurostat, Harmonised Index of Consumer Prices",
            capabilities=(
                CapabilityDescriptor(
                    id="cost_of_living.index",
                    summary=(
                        "Get annual HICP inflation rates by country or eurozone (EA) and month. "
                        "Select a COICOP basket, such as food and non-alcoholic beverages (CP01)."
                    ),
                    input_model=CostOfLivingOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"cost_of_living.index"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "cost_of_living.index":
            return await self._index(cast(CostOfLivingOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _index(self, options: CostOfLivingOptions) -> AdapterResult:
        query_params: list[tuple[str, str]] = [
            ("lang", "EN"),
            ("sinceTimePeriod", f"{options.year}-01"),
            ("untilTimePeriod", f"{options.year}-12"),
            ("coicop", options.coicop),
        ]
        query_params.extend(("geo", code) for code in options.countries)
        url = (
            "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/prc_hicp_manr?"
            + "&".join(f"{key}={quote(str(value))}" for key, value in query_params)
        )
        result = await self._http.get(url, allowed_hosts=EUROSTAT_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(
                f"No HICP data for {options.countries} in {options.year}"
            )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Eurostat response")
        records = _jsonstat_records(payload, options)
        return AdapterResult(
            data={"records": records, "count": len(records)},
            source_urls=[result.url],
            license="CC BY 4.0 (Eurostat)",
            attribution="Eurostat, Harmonised Index of Consumer Prices",
            primitives=_eurostat_primitives(records),
        )


def _jsonstat_records(
    payload: dict[str, JsonValue], options: CostOfLivingOptions
) -> list[dict[str, JsonValue]]:
    dimension_ids = [str(item) for item in as_list(payload.get("id"), context="Eurostat id")]
    sizes = [int_value(item) or 0 for item in as_list(payload.get("size"), context="Eurostat size")]
    dimensions = as_object(payload.get("dimension"), context="Eurostat dimensions")
    values = payload.get("value")
    if isinstance(values, dict):
        value_map: dict[str, JsonValue] | None = values
    elif isinstance(values, list):
        value_map = {str(index): item for index, item in enumerate(values) if item is not None}
    else:
        value_map = None
    if not dimension_ids or value_map is None or len(dimension_ids) != len(sizes):
        raise UpstreamError("Eurostat response is missing JSON-stat dimensions or values")
    labels: dict[str, dict[str, str]] = {}
    indices: dict[str, dict[str, int]] = {}
    for dim in dimension_ids:
        spec = as_object(dimensions.get(dim) if isinstance(dimensions, dict) else None,
                         context=f"Eurostat dimension {dim}")
        categories = as_object(spec.get("category"), context=f"Eurostat category {dim}")
        index_map = as_object(categories.get("index"), context=f"Eurostat index {dim}")
        raw_labels = categories.get("label")
        label_map = raw_labels if isinstance(raw_labels, dict) else {}
        indices[dim] = {str(code): int_value(idx) or 0 for code, idx in index_map.items()}
        labels[dim] = {str(code): str(text) for code, text in label_map.items()}
    strides: dict[str, int] = {}
    stride = 1
    for dim, size in zip(reversed(dimension_ids), reversed(sizes), strict=False):
        strides[dim] = stride
        stride *= size
    coicop_label = labels.get("coicop", {}).get(options.coicop, options.coicop)
    records: list[dict[str, JsonValue]] = []
    geos = [code for code in options.countries if code in indices.get("geo", {})]
    times = sorted(indices.get("time", {}), key=lambda code: indices["time"][code])
    for code, month in product(geos, times):
        flat = sum(
            indices[dim].get(next_key, 0) * strides[dim]
            for dim, next_key in (
                ("freq", next(iter(indices.get("freq", {})), "")),
                ("unit", next(iter(indices.get("unit", {})), "")),
                ("coicop", options.coicop),
                ("geo", code),
                ("time", month),
            )
        )
        value = value_map.get(str(flat))
        if value is None:
            continue
        record: dict[str, JsonValue] = {
            "geo": code,
            "geo_label": labels.get("geo", {}).get(code, code),
            "time": month,
            "coicop": options.coicop,
            "coicop_label": coicop_label,
            "unit": labels.get("unit", {}).get(
                next(iter(indices.get("unit", {})), ""), "RCH_A"
            ),
            "value": value,
        }
        records.append(record)
    return records


def _eurostat_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        month = text_value(record.get("time"))
        observed = None
        if month and len(month) >= 7 and month[4] in ("M", "-"):
            try:
                observed = datetime(int(month[:4]), int(month[5:7]), 1)
            except ValueError:
                observed = parse_datetime(month)
        title = (
            f"HICP inflation {record.get('geo_label')} {month} "
            f"({record.get('coicop_label')})"
        )
        primitives.append(
            Observation(
                id=primitive_id("eurostat", "hicp", record.get("geo"), month, record.get("coicop")),
                provider="eurostat",
                title=title,
                metric="hicp_inflation_rate",
                value=record.get("value"),
                unit="percent",
                observed_at=observed,
                dimensions={
                    "geo": str(record.get("geo") or ""),
                    "time": str(month or ""),
                    "coicop": str(record.get("coicop") or ""),
                },
                identifiers={"dataset": "prc_hicp_manr"},
                attributes=dict(record),
            )
        )
    return primitives


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        OpenPricesAdapter(http),
        OpenBeautyFactsAdapter(http),
        CpscAdapter(http),
        UkLandRegistryAdapter(http),
    ]
