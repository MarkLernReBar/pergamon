"""City and state business-license registers on Socrata open-data portals.

Provider `business-licenses` searches municipal and state establishment
registers (active licenses, registered businesses) by business name. Every
site exposes the same `businesses.search` capability over SoQL `$where`
name matching and returns business-only fields — names, license or registry
identifiers, premises address, industry, status — with no individual owner,
contact, or consumer data selected.

A status is the word or code of the publisher. It says nothing about the term of a license, so a
row also carries the last day where the register gives one, and ``in_force`` puts the two together.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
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
from pergamon.primitives import Organization, Primitive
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
    any_status: bool = Field(
        default=False,
        description=(
            "true also returns the rows that Chicago, New York and Colorado hold with another "
            "status, such as revoked or delinquent ones. Without it they are only counted."
        ),
    )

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
    # What the register says about its rows, and what it leaves open.
    note: str
    licenses: bool = True
    license_column: str | None = None
    status_column: str | None = None
    # Only rows with this status are returned, unless the caller asks for every status.
    searched_status: str | None = None
    # A license with one of these is in force until its last day, and with one of those it is not.
    live: tuple[str, ...] = ()
    ended: tuple[str, ...] = ()
    meanings: Mapping[str, str] = field(default_factory=dict)
    first_day: str | None = None
    last_day: str | None = None
    last_day_name: str = "expiration_date"
    changed_column: str | None = None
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


_TERM_FACTS = (
    "license_number",
    "license_status",
    "status_label",
    "effective_date",
    "status_changed_on",
    "in_force",
    "last_inspected_on",
    "name_match",
)


def _is_past(spec: _SiteSpec, row: dict[str, JsonValue]) -> bool:
    last = _day(row, spec.last_day) if spec.last_day else None
    return bool(last) and str(last) < datetime.now(UTC).date().isoformat()


def _in_force(spec: _SiteSpec, row: dict[str, JsonValue]) -> bool | None:
    """Whether status and dates together say so. None where the register does not settle it."""
    status = _pick(row, spec.status_column) if spec.status_column else None
    first = _day(row, spec.first_day) if spec.first_day else None
    if status in spec.ended or _is_past(spec, row):
        return False
    if first and first > datetime.now(UTC).date().isoformat():
        return False
    dated = spec.last_day and _day(row, spec.last_day)
    return True if dated and (status in spec.live or not spec.status_column) else None


def _term(spec: _SiteSpec, row: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """The license and its term, as far as the register gives them."""
    status = _pick(row, spec.status_column) if spec.status_column else None
    facts: dict[str, JsonValue] = {
        "license_number": _pick(row, spec.license_column) if spec.license_column else None,
        "license_status": status if spec.licenses else None,
        "status_label": spec.meanings.get(status or ""),
        "effective_date": _day(row, spec.first_day) if spec.first_day else None,
        spec.last_day_name: _day(row, spec.last_day) if spec.last_day else None,
        "status_changed_on": _day(row, spec.changed_column) if spec.changed_column else None,
        "in_force": _in_force(spec, row),
    }
    return {name: value for name, value in facts.items() if value is not None}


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
            "license_number": _pick(row, "license_number"),
            "site_number": _pick(row, "site_number"),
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
    ) | {"last_inspected_on": _day(row, "inspection_date")}


_SITES: tuple[_SiteSpec, ...] = (
    _SiteSpec(
        key="chicago",
        label="Chicago business licenses",
        host="data.cityofchicago.org",
        dataset="r5kz-chrr",
        title="Business Licenses - City of Chicago",
        columns=(
            "license_id",
            "license_number",
            "account_number",
            "site_number",
            "legal_name",
            "doing_business_as_name",
            "address",
            "city",
            "state",
            "zip_code",
            "license_description",
            "license_status",
            "license_status_change_date",
            "license_start_date",
            "expiration_date",
        ),
        name_column="doing_business_as_name",
        other_name_column="legal_name",
        build=_chicago,
        note=(
            "AAI says that Chicago issued the license, not that the license still runs. Each row "
            "is one term of a license and not one business. registration_number is the city's ID "
            "of that term and changes with a renewal, and license_number stays the same."
        ),
        license_column="license_number",
        status_column="license_status",
        searched_status="AAI",
        live=("AAI",),
        ended=("AAC", "REV"),
        meanings={
            "AAI": "The license was issued.",
            "AAC": "The license was cancelled.",
            "REV": "The license was revoked.",
            "REA": "The revocation of the license was appealed.",
        },
        first_day="license_start_date",
        last_day="expiration_date",
        changed_column="license_status_change_date",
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
            "address_building",
            "address_street_name",
            "address_city",
            "address_state",
            "address_zip",
        ),
        name_column="business_name",
        other_name_column="dba_trade_name",
        build=_new_york,
        note="A license that is Ready for Renewal runs until its expiration_date.",
        license_column="license_nbr",
        status_column="license_status",
        searched_status="Active",
        live=("Active", "Ready for Renewal"),
        meanings={"Ready for Renewal": "The city takes renewals before the term ends."},
        last_day="lic_expir_dd",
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
            "location_end_date",
        ),
        name_column="business_name",
        build=_los_angeles,
        note=(
            "Los Angeles lists businesses with an active tax registration and gives no license "
            "status. Firms that closed without telling the city are still in the list."
        ),
        last_day="location_end_date",
        last_day_name="location_end_date",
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
        note="Seattle lists active tax certificates and gives neither a status nor a last day.",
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
        note=(
            "license_status is the city's own word for the license. No last day is read, so this "
            "does not show whether a license still runs."
        ),
        status_column="jobstatusdesc",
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
        note=(
            "These are companies in the state register and not licenses. status is their standing "
            "with the state, which has no last day."
        ),
        licenses=False,
        status_column="entitystatus",
        searched_status="Good Standing",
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
        note="Delaware gives the days of the current license and no status.",
        license_column="license_number",
        first_day="current_license_valid_from",
        last_day="current_license_valid_to",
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
        note=(
            "This Washington table gives no status and no date, so it does not show whether a "
            "business still trades."
        ),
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
        note=(
            "Austin lists food places that were inspected and gives no license status. A place can "
            "have closed after last_inspected_on."
        ),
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
# Business and license fields only: owner/principal, phone and mailing address are never selected.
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
    "businesstypecodedesc",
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
        "business_type": _pick(row, "businesstypecodedesc"),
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
        industry=_pick(row, "contractorlicensetypecodedesc"),
        attributes={
            key: value for key, value in present.items() if key not in ("business_name", "ubi")
        },
    )
    return {**present, "record_url": url}, organization


# Names that hold the letters asked for. More than this is a search for a trade, not for a company.
_MOST_NAMES = 5_000


def _wa_active(fields: Mapping[str, JsonValue]) -> bool:
    """Whether L&I calls a license active and its last day has not passed."""
    last = str(fields.get("expiration_date") or "9999")
    return fields.get("status") == "ACTIVE" and last >= datetime.now(UTC).date().isoformat()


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
    if industry is not None:
        if spec.industry_column is None:
            raise UpstreamError(f"Site '{spec.key}' does not support an industry filter")
        clauses.append(f"upper({spec.industry_column}) like upper('%{_like_literal(industry)}%')")
    return " and ".join(clauses)


def _license_primitive(provider: str, spec: _SiteSpec, record: dict[str, JsonValue]) -> Primitive:
    """The shared organization, with the facts of the license and how near the name is."""
    item = _organization(provider, {**record, "id": f"{spec.key}:{record['id']}"})
    names = (*_TERM_FACTS, spec.last_day_name)
    more = {name: record[name] for name in names if record.get(name) is not None}
    return item.model_copy(update={"attributes": {**item.attributes, **more}})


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
        asked = spec.searched_status
        result = await self._http.get(
            f"https://{spec.host}/resource/{spec.dataset}.json",
            allowed_hosts=(spec.host,),
            params={
                "$select": ",".join(spec.columns),
                "$where": where,
                # Every status is read, so that the rows left out can be told. The ones asked for
                # come first and are not pushed out of a full answer.
                "$order": f"({spec.status_column} = {sql_text(asked)}) desc, :id"
                if asked
                else ":id",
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
        left_out: Counter[str] = Counter()
        cut = len(payload) == _MOST_NAMES
        whole = not cut
        if asked and spec.status_column:
            others = [_pick(row, spec.status_column) or "not given" for row in rows]
            # A full answer that ends in another status holds every row with the one asked for.
            whole = not cut or (not options.any_status and others[-1] not in (asked, "not given"))
            if not options.any_status:
                kept = [one for one in near if _pick(one[1], spec.status_column) == asked]
                left_out.update(
                    status
                    for _, row in near
                    if (status := _pick(row, spec.status_column) or "not given") != asked
                )
                near = kept
        # A license that has ended stands behind the ones with an equally near name.
        near.sort(key=lambda one: (MATCHES.index(one[0]), _in_force(spec, one[1]) is False))
        past = sum(_is_past(spec, row) for _, row in near)
        end = min(options.offset + options.limit, len(near))
        records: list[dict[str, JsonValue]] = [
            {**spec.build(row), **_term(spec, row), "name_match": match}
            for match, row in near[options.offset : end]
        ]
        for record in records:
            if not record.get("id"):
                raise UpstreamError("Missing establishment identifier")
        primitives = [_license_primitive(self.provider_id, spec, record) for record in records]
        parts = []
        if cut:
            parts.append(f"Only the first {_MOST_NAMES:,} names were read. Add a word.")
        if asked and not options.any_status:
            parts.append(f"Only rows with status {asked} are returned.")
        if left_out:
            told = ", ".join(f"{count:,} {status}" for status, count in left_out.most_common())
            parts.append(
                f"{'At least ' if cut else ''}{left_out.total():,} more that fit have another "
                f"status and are left out: {told}. Set any_status to true to see them."
            )
        if past:
            parts.append(
                f"{past:,} of the {len(near):,} rows that fit are past {spec.last_day_name}, so "
                "they have ended."
            )
        note = " ".join((*parts, spec.note, CANDIDATE_NOTE))
        return AdapterResult(
            data={
                "site": spec.key,
                "register": spec.label,
                "query": options.query,
                "industry": options.industry,
                "count": len(records),
                "total": len(near) if whole else None,
                **({"past_last_day_in_total": past} if spec.last_day else {}),
                **({"left_out_by_status": dict(left_out)} if asked else {}),
                **({"status_meanings": dict(spec.meanings)} if spec.meanings else {}),
                "records": cast(JsonValue, records),
                "note": note,
            },
            source_urls=[result.url],
            page=Page(
                total=len(near) if whole else None,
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
            for fields, item in found:
                fields["name_match"] = match = wanted.match(str(fields["business_name"]))
                item.attributes["name_match"] = match
            found = [one for one in found if one[0]["name_match"]]
            # A company can hold an expired license next to one that is active.
            found.sort(key=lambda one: str(one[0].get("expiration_date") or ""), reverse=True)
            found.sort(
                key=lambda one: (
                    MATCHES.index(cast(NameMatch, one[0]["name_match"])) > 1,
                    not _wa_active(one[0]),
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
            others.sort(key=lambda one: not _wa_active(one))
            fields["other_registrations"] = len(others)
            fields["others_of_this_business"] = cast(JsonValue, others[:10])
        near = [one for one, _ in found if one.get("name_match") in MATCHES[:2]]
        end = options.offset + len(page)
        note = "other_registrations counts the other licenses under the same UBI number."
        if wanted:
            active = sum(map(_wa_active, near))
            note = (
                f"{len(near)} licenses have this name but for its ending, {active} of them active "
                "and not past expiration_date. "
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
