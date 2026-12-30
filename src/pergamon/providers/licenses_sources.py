"""City and state business-license registers on Socrata open-data portals.

Provider `business-licenses` searches municipal and state establishment
registers (active licenses, registered businesses) by business name. Every
site exposes the same `businesses.search` capability over SoQL `$where`
name matching and returns published register fields: names, license or registry
identifiers, addresses, registered agents, phones, industry, and status.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.company_names import (
    CANDIDATE_NOTE,
    MATCHES,
    NameMatch,
    WantedName,
    name_words,
    sql_text,
)
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import primitive_id, string_value
from pergamon.primitives import Organization
from pergamon.providers.base import SourceAdapter
from pergamon.providers.business_sources import _organization, _record
from pergamon.providers.permit_contractors import CAPABILITY as CONTRACTOR_PERMITS
from pergamon.providers.permit_contractors import PermitContractors, PermitTable
from pergamon.providers.pest_control_licenses import CAPABILITY as PEST_CONTROL
from pergamon.providers.pest_control_licenses import PestControlLicenses, PestControlTable
from pergamon.providers.utils import as_list, as_object

SiteKey = Literal[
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
    site: SiteKey
    query: str = Field(min_length=1, max_length=120, pattern=r"^[\x20-\x7E]+$")
    limit: int = Field(default=25, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=10_000)
    industry: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def check_filters(self) -> BusinessesSearchOptions:
        if not name_words(self.query):
            raise ValueError("The name has no searchable characters")
        if self.industry is not None:
            if not _SITES_BY_KEY[self.site].industry_column:
                raise ValueError(f"Site '{self.site}' does not support an industry filter")
            _like_literal(self.industry)
        return self


class WashingtonContractorsOptions(BaseModel, extra="forbid"):
    """Look up one license number or search part of the business name."""

    license_number: str | None = Field(
        default=None, min_length=6, max_length=20, pattern=r"^[A-Za-z0-9*&#-]+$"
    )
    query: str | None = Field(
        default=None,
        min_length=1,
        max_length=120,
        pattern=r"^[\x20-\x7E]+$",
        description=(
            "Business name. Punctuation, Inc or LLC and short forms such as Constr do not matter."
        ),
    )
    license_type: str | None = Field(
        default=None, min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"
    )
    limit: int = Field(default=25, ge=1, le=200)
    offset: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def check_lookup(self) -> WashingtonContractorsOptions:
        if (self.license_number is None) == (self.query is None):
            raise ValueError("Provide exactly one of license_number or query")
        if self.query is not None:
            self.query = self.query.strip()
            if not self.query or "%" in self.query or "_" in self.query:
                raise ValueError("Supply a business name without wildcard characters")
            if not name_words(self.query):
                raise ValueError("Use at least one letter or number of the name")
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
    # Another column with a name of the business, such as its legal or its trade name.
    other_name_column: str | None = None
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
    extra: dict[str, JsonValue] = {}
    if phone := _pick(row, "contact_phone"):
        extra["phone"] = phone
    if exp := _day(row, "lic_expir_dd"):
        extra["expiration_date"] = exp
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
        extra=extra,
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
    principal_street = " ".join(
        filter(None, (_pick(row, "principaladdress1"), _pick(row, "principaladdress2")))
    )
    agent_person = " ".join(
        filter(
            None,
            (
                _pick(row, "agentfirstname"),
                _pick(row, "agentmiddlename"),
                _pick(row, "agentlastname"),
                _pick(row, "agentsuffix"),
            ),
        )
    )
    agent = _pick(row, "agentorganizationname") or agent_person or None
    agent_addr = _location(
        row,
        "agentprincipaladdress1",
        "agentprincipalcity",
        "agentprincipalstate",
        "agentprincipalzipcode",
    )
    extra: dict[str, JsonValue] = {}
    if agent:
        extra["registered_agent"] = agent
    if agent_addr:
        extra["registered_agent_address"] = agent_addr
    return _record(
        record_id=_pick(row, "entityid") or "",
        name=_pick(row, "entityname") or "",
        jurisdiction="Colorado, United States",
        record_url="https://data.colorado.gov/resource/4ykn-tg5h",
        registration_number=_pick(row, "entityid"),
        registration_date=_day(row, "entityformdate"),
        status=_pick(row, "entitystatus"),
        legal_form=_pick(row, "entitytype"),
        address=principal_street or None,
        location=_location(row, "principalcity", "principalstate", "principalzipcode"),
        identifiers={"entity_id": _pick(row, "entityid")},
        extra=extra,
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
        other_name_column="legal_name",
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
            "lic_expir_dd",
            "contact_phone",
            "address_building",
            "address_street_name",
            "address_city",
            "address_state",
            "address_zip",
        ),
        name_column="business_name",
        other_name_column="dba_trade_name",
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
        other_name_column="business_legal_name",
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
            "principaladdress1",
            "principaladdress2",
            "principalcity",
            "principalstate",
            "principalzipcode",
            "agentfirstname",
            "agentmiddlename",
            "agentlastname",
            "agentsuffix",
            "agentorganizationname",
            "agentprincipaladdress1",
            "agentprincipalcity",
            "agentprincipalstate",
            "agentprincipalzipcode",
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
        other_name_column="trade_name",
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
        other_name_column="legalname",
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


_WA_HOST = "data.wa.gov"
_WA_DATASET = "m8qx-ubtq"
_WA_NUMBER = "contractorlicensenumber"
_WA_NAME = "businessname"
_WA_TYPE = "contractorlicensetypecode"
_WA_COLUMNS: tuple[str, ...] = (
    _WA_NUMBER,
    _WA_NAME,
    "ubi",
    _WA_TYPE,
    "contractorlicensetypecodedesc",
    "contractorlicensestatus",
    "statuscode",
    "licenseeffectivedate",
    "licenseexpirationdate",
    "contractorlicensesuspenddate",
    "specialtycode1",
    "specialtycode1desc",
    "specialtycode2",
    "specialtycode2desc",
    "businesstypecodedesc",
    "primaryprincipalname",
    "phonenumber",
    "address1",
    "address2",
    "city",
    "state",
    "zip",
)
_WA_SOURCE = {
    "dataset": "L&I Contractor License Data - General",
    "id": _WA_DATASET,
    "publisher": "Washington State Department of Labor & Industries",
    "page": "https://data.wa.gov/d/m8qx-ubtq",
    "authoritative_lookup": "https://secure.lni.wa.gov/verify/",
}
_WA_CAVEAT = (
    "L&I reports status and expiration dates. A match is not an official verification. "
    "Confirm the license number with L&I. Similar names and separate reissued licenses can appear."
)
_WA_LICENSE = "Open Data Commons Public Domain Dedication and License (ODC PDDL)"
_WA_ATTRIBUTION = "Washington State Department of Labor & Industries (data.wa.gov)"


def _wa_license(row: dict[str, JsonValue]) -> tuple[dict[str, JsonValue], Organization]:
    number = _pick(row, _WA_NUMBER)
    name = _pick(row, _WA_NAME)
    if not number or not name:
        raise UpstreamError("Washington contractor row is missing a license number or name")
    ubi = _pick(row, "ubi")
    street = " ".join(filter(None, (_pick(row, "address1"), _pick(row, "address2")))) or None
    loc = _location(row, "city", "state", "zip")
    address = ", ".join(filter(None, (street, loc))) or None
    fields: dict[str, JsonValue] = {
        "license_number": number,
        "business_name": name,
        "ubi": ubi,
        "license_type_code": _pick(row, _WA_TYPE),
        "license_type": _pick(row, "contractorlicensetypecodedesc"),
        "status": _pick(row, "contractorlicensestatus"),
        "status_code": _pick(row, "statuscode"),
        "effective_date": _day(row, "licenseeffectivedate"),
        "expiration_date": _day(row, "licenseexpirationdate"),
        "suspend_date": _day(row, "contractorlicensesuspenddate"),
        "specialty_code": _pick(row, "specialtycode1"),
        "specialty": _pick(row, "specialtycode1desc"),
        "specialty_2_code": _pick(row, "specialtycode2"),
        "specialty_2": _pick(row, "specialtycode2desc"),
        "business_type": _pick(row, "businesstypecodedesc"),
        "principal_name": _pick(row, "primaryprincipalname"),
        "phone": _pick(row, "phonenumber"),
        "address": address,
        "city": _pick(row, "city"),
        "state": _pick(row, "state"),
        "zip": _pick(row, "zip"),
    }
    present = {key: value for key, value in fields.items() if value is not None}
    url = (
        f"https://{_WA_HOST}/resource/{_WA_DATASET}.json?{_WA_NUMBER}={quote(number, safe='')}"
        f"&$select={','.join(_WA_COLUMNS)}"
    )
    organization = Organization(
        id=primitive_id("business-licenses", "washington-contractor", number),
        provider="business-licenses",
        title=name,
        name=name,
        url=url,
        identifiers={
            "contractor_license_number": number,
            **({"ubi": ubi} if ubi else {}),
        },
        jurisdiction="Washington, United States",
        headquarters=address,
        location=loc,
        industry=_pick(row, "contractorlicensetypecodedesc"),
        attributes={
            key: value
            for key, value in present.items()
            if key not in ("license_number", "business_name", "ubi")
        },
    )
    return {**present, "record_url": url}, organization


# Names that hold the letters asked for. More than this is a search for a trade, not for a company.
_MOST_NAMES = 5_000


def _wa_registration(fields: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    kept = ("license_number", "business_name", "license_type", "status", "expiration_date")
    return {key: fields[key] for key in kept if key in fields}


def _like_literal(value: str) -> str:
    """Reduce a query to a literal fragment safe inside a single-quoted SoQL LIKE."""
    cleaned = value
    for char in ("\\", '"', "'", "%", "_"):
        cleaned = cleaned.replace(char, "")
    cleaned = cleaned.strip()
    if not cleaned:
        raise ValueError("Query has no searchable characters after sanitizing")
    return cleaned


def _name_columns(spec: _SiteSpec) -> list[str]:
    return [column for column in (spec.name_column, spec.other_name_column) if column]


def _build_where(spec: _SiteSpec, wanted: WantedName, industry: str | None) -> str:
    clauses = [wanted.sql(*_name_columns(spec))]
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
        self._permits = PermitTable(http)
        self._pest_control = PestControlTable(http)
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
                        "Search one site's business register by business name (query), however it "
                        "is punctuated, with optional industry keyword, limit, and offset paging."
                    ),
                    input_model=BusinessesSearchOptions,
                ),
                CapabilityDescriptor(
                    id="contractors.washington",
                    summary=(
                        "Search Washington contractor licenses by number or business name. "
                        "Filter by license type (EC for electrical). Read L&I status, specialty "
                        "and expiration date for each distinct license."
                    ),
                    input_model=WashingtonContractorsOptions,
                ),
                PermitTable.descriptor,
                PestControlTable.descriptor,
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"businesses.search", "contractors.washington", CONTRACTOR_PERMITS, PEST_CONTROL}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "businesses.search":
            return await self._search(cast(BusinessesSearchOptions, options))
        if capability_id == "contractors.washington":
            return await self._contractors(cast(WashingtonContractorsOptions, options))
        if capability_id == CONTRACTOR_PERMITS:
            return await self._permits.search(cast(PermitContractors, options))
        if capability_id == PEST_CONTROL:
            return await self._pest_control.search(cast(PestControlLicenses, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BusinessesSearchOptions) -> AdapterResult:
        spec = _SITES_BY_KEY[options.site]
        wanted = WantedName(options.query)
        where = _build_where(spec, wanted, options.industry)
        result = await self._http.get(
            f"https://{spec.host}/resource/{spec.dataset}.json",
            allowed_hosts=(spec.host,),
            params={
                "$select": ",".join(spec.columns),
                "$where": where,
                "$order": ":id",
                "$limit": _MOST_NAMES,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_list(result.json(), context=spec.label)
        rows = [as_object(row) for row in payload]
        if spec.dedupe_key and spec.dedupe_date_column:
            rows = _latest_per_key(rows, spec.dedupe_key, spec.dedupe_date_column)
        near = [
            (match, row)
            for row in rows
            if (match := wanted.match(*(_pick(row, column) for column in _name_columns(spec))))
        ]
        near.sort(key=lambda one: MATCHES.index(one[0]))
        end = min(options.offset + options.limit, len(near))
        records: list[dict[str, JsonValue]] = [
            {**spec.build(row), "name_match": match} for match, row in near[options.offset : end]
        ]
        for record in records:
            if not record.get("id"):
                raise UpstreamError("Missing establishment identifier")
        primitives = [
            _organization(self.provider_id, {**record, "id": f"{spec.key}:{record['id']}"})
            for record in records
        ]
        cut = len(payload) == _MOST_NAMES
        note = CANDIDATE_NOTE
        if spec.status_filter:
            note = f"Only active licenses are searched. {note}"
        if cut:
            note = f"Only the first {_MOST_NAMES:,} names were read. Add a word. {note}"
        return AdapterResult(
            data={
                "site": spec.key,
                "register": spec.label,
                "query": options.query,
                "industry": options.industry,
                "count": len(records),
                "total": None if cut else len(near),
                "records": cast(JsonValue, records),
                "note": note,
            },
            source_urls=[result.url],
            page=Page(
                total=None if cut else len(near),
                next_cursor=str(end) if options.offset < end < len(near) else None,
            ),
            primitives=primitives,
            license=_SITE_LICENSES[spec.key],
            attribution=_SITE_ATTRIBUTION[spec.key],
        )

    async def _washington(
        self, clauses: list[str], *, limit: int, order: str = _WA_NUMBER
    ) -> tuple[list[tuple[dict[str, JsonValue], Organization]], HttpResult]:
        result = await self._http.get(
            f"https://{_WA_HOST}/resource/{_WA_DATASET}.json",
            allowed_hosts=(_WA_HOST,),
            params={
                "$select": ",".join(_WA_COLUMNS),
                "$where": " and ".join(clauses),
                "$order": order,
                "$limit": limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_list(result.json(), context="Washington L&I contractor licenses")
        return [_wa_license(as_object(row)) for row in payload], result

    async def _contractors(self, options: WashingtonContractorsOptions) -> AdapterResult:
        clauses = []
        wanted = WantedName(options.query) if options.query is not None else None
        if options.license_number is not None:
            clauses.append(f"upper({_WA_NUMBER}) = upper('{options.license_number}')")
        if wanted:
            clauses.append(wanted.sql(_WA_NAME))
        if options.license_type is not None:
            clauses.append(f"{_WA_TYPE} = '{options.license_type.upper()}'")
        found, result = await self._washington(
            clauses,
            limit=_MOST_NAMES,
            order=f"(contractorlicensestatus = 'ACTIVE') desc, {_WA_NUMBER}",
        )
        cut = len(found) == _MOST_NAMES
        for fields, _ in found:
            if options.license_number and str(fields["license_number"]).upper() != (
                options.license_number.upper()
            ):
                raise UpstreamError("Washington returned a different license number")
            if options.license_type and (
                fields.get("license_type_code") != options.license_type.upper()
            ):
                raise UpstreamError("Washington returned a different license type")
        if wanted:
            for fields, _ in found:
                fields["name_match"] = wanted.match(str(fields["business_name"]))
            found = [one for one in found if one[0]["name_match"]]
            # A company can hold an expired license next to one that is active.
            found.sort(key=lambda one: str(one[0].get("expiration_date") or ""), reverse=True)
            found.sort(
                key=lambda one: (
                    MATCHES.index(cast(NameMatch, one[0]["name_match"])) > 1,
                    one[0].get("status") != "ACTIVE",
                    MATCHES.index(cast(NameMatch, one[0]["name_match"])),
                )
            )
        page = found[options.offset : options.offset + options.limit]
        licenses = [fields for fields, _ in page]
        businesses = sorted({str(fields["ubi"]) for fields in licenses if fields.get("ubi")})
        by_business: dict[str, list[dict[str, JsonValue]]] = {}
        if businesses:
            same, _ = await self._washington(
                [f"ubi in ({', '.join(map(sql_text, businesses))})"], limit=_MOST_NAMES
            )
            for fields, _ in same:
                by_business.setdefault(str(fields.get("ubi")), []).append(fields)
        for fields in licenses:
            others = [
                _wa_registration(one)
                for one in by_business.get(str(fields.get("ubi")), [])
                if one["license_number"] != fields["license_number"]
            ]
            others.sort(key=lambda one: one.get("status") != "ACTIVE")
            fields["other_registrations"] = len(others)
            fields["others_of_this_business"] = cast(JsonValue, others[:10])
        near = [one for one, _ in found if one.get("name_match") in MATCHES[:2]]
        end = options.offset + len(page)
        note = "other_registrations counts the other licenses under the same UBI number."
        if wanted:
            active = sum(one.get("status") == "ACTIVE" for one in near)
            note = (
                f"{len(near)} licenses have this name but for its ending, {active} of them active. "
                f"{len(found) - len(near)} more hold the words. {note} {CANDIDATE_NOTE}"
            )
        if cut:
            note = f"Only the first {_MOST_NAMES:,} names were read. Add a word. {note}"
        return AdapterResult(
            data={
                "source": _WA_SOURCE,
                "limitations": _WA_CAVEAT,
                "license_number": options.license_number,
                "query": options.query,
                "license_type": options.license_type.upper() if options.license_type else None,
                "count": len(licenses),
                "total": None if cut else len(found),
                "licenses": cast(JsonValue, licenses),
                "note": note,
            },
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=Page(
                total=None if cut else len(found),
                next_cursor=str(end) if page and end < len(found) else None,
            ),
            primitives=[primitive for _, primitive in page],
            license=_WA_LICENSE,
            attribution=_WA_ATTRIBUTION,
        )


def _latest_per_key(
    rows: list[dict[str, JsonValue]], key: str, date_column: str
) -> list[dict[str, JsonValue]]:
    """Keep the newest row per business key so repeated inspections yield one record."""
    latest: dict[str, dict[str, JsonValue]] = {}
    for row in rows:
        identifier = string_value(row.get(key))
        if not identifier:
            raise UpstreamError("Missing establishment identifier")
        current = latest.get(identifier)
        if current is None or (string_value(row.get(date_column)) or "") >= (
            string_value(current.get(date_column)) or ""
        ):
            latest[identifier] = row
    return sorted(latest.values(), key=lambda row: string_value(row.get(key)) or "")


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [BusinessLicensesAdapter(http)]
