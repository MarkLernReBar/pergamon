"""City and state business-license registers on Socrata open-data portals.

Provider `business-licenses` searches municipal and state establishment
registers (active licenses, registered businesses) by business name. Every
site exposes the same `businesses.search` capability over SoQL `$where`
name matching and returns business-only fields — names, license or registry
identifiers, premises address, industry, status — with no individual owner,
contact, or consumer data selected.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import string_value
from pergamon.providers.base import SourceAdapter
from pergamon.providers.business_sources import _organization, _record
from pergamon.providers.utils import as_list, as_object

_SiteKey = Literal[
    "austin",
    "calgary",
    "chicago",
    "colorado",
    "delaware",
    "los-angeles",
    "new-york",
    "seattle",
    "washington",
]


class BusinessesSearchOptions(BaseModel, extra="forbid"):
    site: _SiteKey
    query: str = Field(min_length=1, max_length=120, pattern=r"^[\x20-\x7E]+$")
    limit: int = Field(default=25, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=10_000)
    industry: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def check_filters(self) -> BusinessesSearchOptions:
        _like_literal(self.query)
        if self.industry is not None:
            if not _SITES_BY_KEY[self.site].industry_column:
                raise ValueError(f"Site '{self.site}' does not support an industry filter")
            _like_literal(self.industry)
        return self


@dataclass(frozen=True)
class _SiteSpec:
    key: str
    label: str
    host: str
    dataset: str
    title: str
    columns: tuple[str, ...]
    name_column: str
    build: Callable[[dict[str, JsonValue]], dict[str, JsonValue]]
    status_filter: str | None = None
    industry_column: str | None = None
    dedupe_key: str | None = None
    dedupe_date_column: str | None = None


def _pick(row: dict[str, JsonValue], key: str) -> str | None:
    return string_value(row.get(key))


def _location(row: dict[str, JsonValue], *keys: str) -> str | None:
    parts = [part for key in keys if (part := _pick(row, key))]
    return ", ".join(parts) or None


def _day(row: dict[str, JsonValue], key: str) -> str | None:
    value = _pick(row, key)
    if value and len(value) >= 10 and value[4] == "-":
        return value[:10]
    return value


def _chicago(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _record(
        record_id=_pick(row, "license_id") or "",
        name=_pick(row, "doing_business_as_name") or _pick(row, "legal_name") or "",
        legal_name=_pick(row, "legal_name"),
        jurisdiction="Chicago, Illinois",
        record_url="https://data.cityofchicago.org/resource/r5kz-chrr",
        registration_number=_pick(row, "license_id"),
        registration_date=_day(row, "license_start_date"),
        status=_pick(row, "license_status"),
        address=_pick(row, "address"),
        location=_location(row, "city", "state", "zip_code"),
        industry=_pick(row, "license_description"),
        identifiers={
            "license_id": _pick(row, "license_id"),
            "account_number": _pick(row, "account_number"),
        },
    )


def _new_york(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    street = " ".join(
        filter(None, (_pick(row, "address_building"), _pick(row, "address_street_name")))
    )
    return _record(
        record_id=_pick(row, "license_nbr") or "",
        name=_pick(row, "dba_trade_name") or _pick(row, "business_name") or "",
        legal_name=_pick(row, "business_name"),
        jurisdiction="New York City, New York",
        record_url="https://data.cityofnewyork.us/resource/w7w3-xahh",
        registration_number=_pick(row, "license_nbr"),
        registration_date=_day(row, "license_creation_date"),
        status=_pick(row, "license_status"),
        address=street or None,
        location=_location(row, "address_city", "address_state", "address_zip"),
        industry=_pick(row, "business_category"),
        identifiers={
            "license_number": _pick(row, "license_nbr"),
            "business_unique_id": _pick(row, "business_unique_id"),
        },
    )


def _los_angeles(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _record(
        record_id=_pick(row, "location_account") or "",
        name=_pick(row, "business_name") or "",
        jurisdiction="Los Angeles, California",
        record_url="https://data.lacity.org/resource/6rrh-rzua",
        registration_number=_pick(row, "location_account"),
        registration_date=_day(row, "location_start_date"),
        address=_pick(row, "street_address"),
        location=_location(row, "city", "zip_code"),
        industry=_pick(row, "primary_naics_description"),
        identifiers={
            "location_account": _pick(row, "location_account"),
            "naics_code": _pick(row, "naics"),
        },
    )


def _seattle(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    account = _pick(row, "city_account_number") or ""
    street = _pick(row, "street_address") or ""
    return _record(
        record_id=f"{account}:{street}" if street else account,
        name=_pick(row, "trade_name") or _pick(row, "business_legal_name") or "",
        legal_name=_pick(row, "business_legal_name"),
        jurisdiction="Seattle, Washington",
        record_url="https://cos-data.seattle.gov/resource/wnbq-64tb",
        registration_number=account or None,
        registration_date=_day(row, "license_start_date"),
        legal_form=_pick(row, "ownership_type"),
        address=_pick(row, "street_address"),
        location=_location(row, "city", "state", "zip"),
        industry=_pick(row, "naics_description"),
        identifiers={
            "city_account_number": account or None,
            "naics_code": _pick(row, "naics_code"),
        },
    )


def _calgary(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _record(
        record_id=_pick(row, "getbusid") or "",
        name=_pick(row, "tradename") or "",
        jurisdiction="Calgary, Alberta, Canada",
        record_url="https://data.calgary.ca/resource/vdjc-pybd",
        registration_number=_pick(row, "getbusid"),
        registration_date=_day(row, "first_iss_dt"),
        status=_pick(row, "jobstatusdesc"),
        address=_pick(row, "address"),
        location=_pick(row, "comdistnm"),
        industry=_pick(row, "licencetypes"),
        identifiers={"business_id": _pick(row, "getbusid")},
    )


def _colorado(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _record(
        record_id=_pick(row, "entityid") or "",
        name=_pick(row, "entityname") or "",
        jurisdiction="Colorado, United States",
        record_url="https://data.colorado.gov/resource/4ykn-tg5h",
        registration_number=_pick(row, "entityid"),
        registration_date=_day(row, "entityformdate"),
        status=_pick(row, "entitystatus"),
        legal_form=_pick(row, "entitytype"),
        identifiers={"entity_id": _pick(row, "entityid")},
    )


def _delaware(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _record(
        record_id=_pick(row, "license_number") or "",
        name=_pick(row, "trade_name") or _pick(row, "business_name") or "",
        legal_name=_pick(row, "business_name"),
        jurisdiction="Delaware, United States",
        record_url="https://data.delaware.gov/resource/5zy2-grhr",
        registration_number=_pick(row, "license_number"),
        registration_date=_day(row, "current_license_valid_from"),
        address=_pick(row, "address_1"),
        location=_location(row, "city", "state"),
        industry=_pick(row, "category"),
        identifiers={"license_number": _pick(row, "license_number")},
    )


def _washington(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _record(
        record_id=_pick(row, "ubi") or "",
        name=_pick(row, "businessname") or "",
        legal_name=_pick(row, "legalname"),
        jurisdiction="Washington, United States",
        record_url="https://data.wa.gov/resource/5t5b-7yy4",
        registration_number=_pick(row, "ubi"),
        location=_pick(row, "city"),
        identifiers={"ubi": _pick(row, "ubi")},
    )


def _austin(row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return _record(
        record_id=_pick(row, "facility_id") or "",
        name=_pick(row, "restaurant_name") or "",
        jurisdiction="Austin, Texas",
        record_url="https://datahub.austintexas.gov/resource/ecmv-9xxi",
        address=_pick(row, "address"),
        location=_pick(row, "zip_code"),
        identifiers={
            "facility_id": _pick(row, "facility_id"),
            "inspection_id": _pick(row, "inspectionid"),
        },
    )


_SITES: tuple[_SiteSpec, ...] = (
    _SiteSpec(
        key="chicago",
        label="Chicago business licenses",
        host="data.cityofchicago.org",
        dataset="r5kz-chrr",
        title="Business Licenses - City of Chicago",
        columns=(
            "license_id",
            "account_number",
            "legal_name",
            "doing_business_as_name",
            "address",
            "city",
            "state",
            "zip_code",
            "license_description",
            "license_status",
            "license_start_date",
        ),
        name_column="doing_business_as_name",
        build=_chicago,
        status_filter='license_status="AAI"',
        industry_column="license_description",
    ),
    _SiteSpec(
        key="new-york",
        label="NYC DCWP issued licenses",
        host="data.cityofnewyork.us",
        dataset="w7w3-xahh",
        title="Issued Licenses (NYC Department of Consumer and Worker Protection)",
        columns=(
            "license_nbr",
            "business_unique_id",
            "business_name",
            "dba_trade_name",
            "business_category",
            "license_type",
            "license_status",
            "license_creation_date",
            "address_building",
            "address_street_name",
            "address_city",
            "address_state",
            "address_zip",
        ),
        name_column="business_name",
        build=_new_york,
        status_filter='license_status="Active"',
        industry_column="business_category",
    ),
    _SiteSpec(
        key="los-angeles",
        label="Los Angeles active businesses",
        host="data.lacity.org",
        dataset="6rrh-rzua",
        title="Listing of Active Businesses - City of Los Angeles",
        columns=(
            "location_account",
            "business_name",
            "street_address",
            "city",
            "zip_code",
            "naics",
            "primary_naics_description",
            "location_start_date",
        ),
        name_column="business_name",
        build=_los_angeles,
        industry_column="primary_naics_description",
    ),
    _SiteSpec(
        key="seattle",
        label="Seattle business license tax certificates",
        host="cos-data.seattle.gov",
        dataset="wnbq-64tb",
        title="Active Business License Tax Certificate - City of Seattle",
        columns=(
            "city_account_number",
            "business_legal_name",
            "trade_name",
            "ownership_type",
            "naics_code",
            "naics_description",
            "license_start_date",
            "street_address",
            "city",
            "state",
            "zip",
        ),
        name_column="trade_name",
        build=_seattle,
        industry_column="naics_description",
    ),
    _SiteSpec(
        key="calgary",
        label="Calgary business licences",
        host="data.calgary.ca",
        dataset="vdjc-pybd",
        title="Business Licenses - The City of Calgary",
        columns=(
            "getbusid",
            "tradename",
            "address",
            "comdistnm",
            "licencetypes",
            "jobstatusdesc",
            "first_iss_dt",
        ),
        name_column="tradename",
        build=_calgary,
        industry_column="licencetypes",
    ),
    _SiteSpec(
        key="colorado",
        label="Colorado business entities",
        host="data.colorado.gov",
        dataset="4ykn-tg5h",
        title="Business Entities in Colorado (Secretary of State)",
        columns=(
            "entityid",
            "entityname",
            "entitystatus",
            "jurisdictonofformation",
            "entitytype",
            "entityformdate",
        ),
        name_column="entityname",
        build=_colorado,
        status_filter='entitystatus="Good Standing"',
    ),
    _SiteSpec(
        key="delaware",
        label="Delaware business licenses",
        host="data.delaware.gov",
        dataset="5zy2-grhr",
        title="Delaware Business Licenses (Division of Revenue)",
        columns=(
            "license_number",
            "business_name",
            "trade_name",
            "category",
            "current_license_valid_from",
            "current_license_valid_to",
            "address_1",
            "city",
            "state",
            "zip",
            "country",
        ),
        name_column="business_name",
        build=_delaware,
        industry_column="category",
    ),
    _SiteSpec(
        key="washington",
        label="Washington UBI registrants",
        host="data.wa.gov",
        dataset="5t5b-7yy4",
        title="Unified Business Identifiers for entities doing business in Washington",
        columns=("ubi", "businessname", "legalname", "city"),
        name_column="businessname",
        build=_washington,
    ),
    _SiteSpec(
        key="austin",
        label="Austin food establishments",
        host="datahub.austintexas.gov",
        dataset="ecmv-9xxi",
        title="Food Establishment Inspection Scores - City of Austin",
        columns=(
            "facility_id",
            "restaurant_name",
            "address",
            "zip_code",
            "inspection_date",
            "process_description",
            "inspectionid",
        ),
        name_column="restaurant_name",
        build=_austin,
        dedupe_key="facility_id",
        dedupe_date_column="inspection_date",
    ),
)

_SITES_BY_KEY: dict[str, _SiteSpec] = {site.key: site for site in _SITES}

_PORTAL_LICENSE = "Portal dataset terms of use; license text at the source link"
_SITE_LICENSES: dict[str, str] = {
    "chicago": "City of Chicago Data Portal terms of use",
    "new-york": "NYC Open Data terms of use",
    "los-angeles": "City of Los Angeles open data terms of use",
    "seattle": "City of Seattle Open Data Program terms",
    "calgary": "City of Calgary Open Data terms of use",
    "colorado": "Colorado Public Information Center dataset terms",
    "delaware": "State of Delaware Open Data Portal terms",
    "washington": "Washington State Open Data terms (data.wa.gov)",
    "austin": "City of Austin Open Data Initiative terms",
}
_SITE_ATTRIBUTION: dict[str, str] = {
    "chicago": "City of Chicago",
    "new-york": "New York City Department of Consumer and Worker Protection",
    "los-angeles": "City of Los Angeles, Office of Finance",
    "seattle": "City of Seattle",
    "calgary": "The City of Calgary",
    "colorado": "Colorado Secretary of State",
    "delaware": "Delaware Division of Revenue",
    "washington": "Washington State Department of Revenue",
    "austin": "Austin Public Health, City of Austin",
}


def _like_literal(value: str) -> str:
    """Reduce a query to a literal fragment safe inside a single-quoted SoQL LIKE."""
    cleaned = value
    for char in ("\\", '"', "'", "%", "_"):
        cleaned = cleaned.replace(char, "")
    cleaned = cleaned.strip()
    if not cleaned:
        raise ValueError("Query has no searchable characters after sanitizing")
    return cleaned


def _build_where(spec: _SiteSpec, query: str, industry: str | None) -> str:
    clauses = [f"upper({spec.name_column}) like upper('%{_like_literal(query)}%')"]
    if spec.status_filter:
        clauses.append(spec.status_filter)
    if industry is not None:
        if spec.industry_column is None:
            raise UpstreamError(f"Site '{spec.key}' does not support an industry filter")
        clauses.append(f"upper({spec.industry_column}) like upper('%{_like_literal(industry)}%')")
    return " and ".join(clauses)


class BusinessLicensesAdapter(SourceAdapter):
    provider_id = "business-licenses"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        sites = ", ".join(site.key for site in _SITES)
        return ProviderDescriptor(
            id=self.provider_id,
            name="Municipal business-license registers",
            description=(
                "Search business-license and establishment registers published "
                "on Socrata open-data portals. Sites: "
                f"{sites}. Prospecting-oriented fields only: business name, license "
                "or registry identifier, premises address, industry, and status."
            ),
            homepage="https://dev.socrata.com",
            license="Dataset-specific portal terms of use; see source_urls per call",
            attribution="City and state open-data publishers",
            capabilities=(
                CapabilityDescriptor(
                    id="businesses.search",
                    summary=(
                        "Search one site's business register by business-name substring "
                        "(query), with optional industry keyword, limit, and offset paging."
                    ),
                    input_model=BusinessesSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"businesses.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "businesses.search":
            return await self._search(cast(BusinessesSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BusinessesSearchOptions) -> AdapterResult:
        spec = _SITES_BY_KEY[options.site]
        where = _build_where(spec, options.query, options.industry)
        result = await self._http.get(
            f"https://{spec.host}/resource/{spec.dataset}.json",
            allowed_hosts=(spec.host,),
            params={
                "$select": ",".join(spec.columns),
                "$where": where,
                "$order": ":id",
                "$limit": options.limit,
                "$offset": options.offset,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_list(result.json(), context=spec.label)
        rows = [as_object(row) for row in payload]
        if spec.dedupe_key and spec.dedupe_date_column:
            rows = _latest_per_key(rows, spec.dedupe_key, spec.dedupe_date_column)
        records = [spec.build(row) for row in rows]
        for record in records:
            if not record.get("id"):
                raise UpstreamError("Missing establishment identifier")
        primitives = [
            _organization(self.provider_id, {**record, "id": f"{spec.key}:{record['id']}"})
            for record in records
        ]
        next_cursor = (
            str(options.offset + options.limit)
            if len(payload) == options.limit and options.offset + options.limit <= 10_000
            else None
        )
        return AdapterResult(
            data={
                "site": spec.key,
                "register": spec.label,
                "query": options.query,
                "industry": options.industry,
                "count": len(records),
                "records": list(records),
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor),
            primitives=primitives,
            license=_SITE_LICENSES[spec.key],
            attribution=_SITE_ATTRIBUTION[spec.key],
        )


def _latest_per_key(
    rows: list[dict[str, JsonValue]], key: str, date_column: str
) -> list[dict[str, JsonValue]]:
    """Keep the newest row per business key so repeated inspections yield one record."""
    latest: dict[str, dict[str, JsonValue]] = {}
    for row in rows:
        identifier = string_value(row.get(key))
        if not identifier:
            continue
        current = latest.get(identifier)
        if current is None or (string_value(row.get(date_column)) or "") >= (
            string_value(current.get(date_column)) or ""
        ):
            latest[identifier] = row
    return sorted(latest.values(), key=lambda row: string_value(row.get(key)) or "")


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [BusinessLicensesAdapter(http)]
