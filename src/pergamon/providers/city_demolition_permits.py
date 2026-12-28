"""Asbestos demolition notifications and city demolition/wrecking permits from official US portals.

Reads nine live zero-key official Socrata registers with server-side filtering and strict
column projection (personal contact names, phones, and email addresses are never requested
or returned):

- **Missouri DNR (`missouri`)** — Statewide Asbestos Demolition/Renovation Notifications
- **Chicago DOE (`chicago-asbestos`)** — Environmental Asbestos and Demolition Notifications
- **Cook County, IL (`cook-county`)** — Asbestos & Demolition Permits
- **Chicago DOB (`chicago`)** — Building Permits (Wrecking/Demolition)
- **Austin (`austin`)** — Issued Construction Permits (Demolition)
- **Seattle (`seattle`)** — Building Permits (Demolition)
- **New York City (`new-york`)** — DOB NOW Build Approved Permits (Full Demolition)
- **New Orleans (`new-orleans`)** — Safety & Permits Building Permits (Demolition)
- **San Francisco (`san-francisco`)** — DBI Building Permits (Demolitions)
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_errors
from pergamon.primitives import Filing, Primitive
from pergamon.providers.base import SourceAdapter

DemolitionJurisdiction = Literal[
    "missouri",
    "chicago-asbestos",
    "cook-county",
    "chicago",
    "austin",
    "seattle",
    "new-york",
    "new-orleans",
    "san-francisco",
]

_TIMEOUT_SECONDS = 25.0
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_DEFAULT_JURISDICTIONS: tuple[DemolitionJurisdiction, ...] = (
    "missouri",
    "chicago-asbestos",
    "cook-county",
    "chicago",
)
_ASBESTOS_JURISDICTIONS: tuple[DemolitionJurisdiction, ...] = (
    "missouri",
    "chicago-asbestos",
    "cook-county",
)
_STATE_TO_JURISDICTIONS: dict[str, tuple[DemolitionJurisdiction, ...]] = {
    "MO": ("missouri",),
    "IL": ("chicago-asbestos", "cook-county", "chicago"),
    "TX": ("austin",),
    "WA": ("seattle",),
    "NY": ("new-york",),
    "LA": ("new-orleans",),
    "CA": ("san-francisco",),
}


@dataclass(frozen=True, slots=True)
class _FeedSpec:
    id: DemolitionJurisdiction
    label: str
    agency: str
    state: str
    default_city: str | None
    record_kind: Literal["asbestos_demolition_notice", "demolition_permit"]
    host: str
    allowed_hosts: tuple[str, ...]
    dataset: str
    select_columns: tuple[str, ...]
    base_where: str | None
    date_column: str
    search_columns: tuple[str, ...]
    contractor_columns: tuple[str, ...]
    address_columns: tuple[str, ...]
    zip_column: str | None
    portal_url: str


FEEDS: dict[DemolitionJurisdiction, _FeedSpec] = {
    "missouri": _FeedSpec(
        id="missouri",
        label="Missouri (Statewide)",
        agency="Missouri Department of Natural Resources",
        state="MO",
        default_city=None,
        record_kind="asbestos_demolition_notice",
        host="data.mo.gov",
        allowed_hosts=("data.mo.gov",),
        dataset="vatz-3gek",
        select_columns=(
            "demo_project",
            "demolition_contractor",
            "projectsite",
            "address",
            "city",
            "county",
            "zip",
            "presentuse",
            "prioruse",
            "asbestostype",
            "asbestos_quantity",
            "demo_date_recieved",
            "demo_start_date",
            "demo_complete",
            "comments",
        ),
        base_where=None,
        date_column="demo_start_date",
        search_columns=("projectsite", "address", "city", "demolition_contractor", "comments"),
        contractor_columns=("demolition_contractor",),
        address_columns=("address",),
        zip_column="zip",
        portal_url="https://data.mo.gov/d/vatz-3gek",
    ),
    "chicago-asbestos": _FeedSpec(
        id="chicago-asbestos",
        label="Chicago, IL (Asbestos & Demolition Notices)",
        agency="Chicago Department of Public Health / DOE",
        state="IL",
        default_city="Chicago",
        record_kind="asbestos_demolition_notice",
        host="data.cityofchicago.org",
        allowed_hosts=("data.cityofchicago.org",),
        dataset="qhb4-qx8k",
        select_columns=(
            "application_id",
            "notification_type",
            "address",
            "owner_applicant",
            "start_date",
            "end_date",
            "comment",
            "data_source",
        ),
        base_where=None,
        date_column="start_date",
        search_columns=("notification_type", "address", "owner_applicant", "comment"),
        contractor_columns=("owner_applicant",),
        address_columns=("address",),
        zip_column=None,
        portal_url="https://data.cityofchicago.org/d/qhb4-qx8k",
    ),
    "cook-county": _FeedSpec(
        id="cook-county",
        label="Cook County, IL",
        agency="Cook County Department of Environment and Sustainability",
        state="IL",
        default_city=None,
        record_kind="asbestos_demolition_notice",
        host="datacatalog.cookcountyil.gov",
        allowed_hosts=("datacatalog.cookcountyil.gov",),
        dataset="gpmj-6p9q",
        select_columns=(
            "permit_number",
            "project_type",
            "address",
            "city",
            "zip_code",
            "facility_type",
            "permit_status",
            "permit_approved_date",
            "project_start_date",
            "project_end_date",
            "contractor",
            "building_floors",
            "building_size",
            "facility_present",
        ),
        base_where=None,
        date_column="permit_approved_date",
        search_columns=("project_type", "address", "city", "contractor", "facility_type"),
        contractor_columns=("contractor",),
        address_columns=("address",),
        zip_column="zip_code",
        portal_url="https://datacatalog.cookcountyil.gov/d/gpmj-6p9q",
    ),
    "chicago": _FeedSpec(
        id="chicago",
        label="Chicago, IL (Building Permits)",
        agency="City of Chicago Department of Buildings",
        state="IL",
        default_city="Chicago",
        record_kind="demolition_permit",
        host="data.cityofchicago.org",
        allowed_hosts=("data.cityofchicago.org",),
        dataset="ydr8-5enu",
        select_columns=(
            "permit_",
            "permit_status",
            "permit_type",
            "application_start_date",
            "issue_date",
            "street_number",
            "street_direction",
            "street_name",
            "work_description",
            "reported_cost",
            "contact_1_type",
            "contact_1_name",
            "contact_2_type",
            "contact_2_name",
            "contact_3_type",
            "contact_3_name",
            "contact_4_type",
            "contact_4_name",
            "contact_5_type",
            "contact_5_name",
        ),
        base_where="permit_type = 'PERMIT - WRECKING/DEMOLITION'",
        date_column="issue_date",
        search_columns=("work_description", "street_name", "contact_1_name", "contact_2_name"),
        contractor_columns=("contact_1_name", "contact_2_name", "contact_3_name"),
        address_columns=("street_name",),
        zip_column=None,
        portal_url="https://data.cityofchicago.org/d/ydr8-5enu",
    ),
    "austin": _FeedSpec(
        id="austin",
        label="Austin, TX",
        agency="City of Austin Development Services Department",
        state="TX",
        default_city="Austin",
        record_kind="demolition_permit",
        host="data.austintexas.gov",
        allowed_hosts=("data.austintexas.gov",),
        dataset="3syk-w9eu",
        select_columns=(
            "permit_number",
            "permit_class",
            "permit_class_mapped",
            "permit_location",
            "original_zip",
            "description",
            "applieddate",
            "issue_date",
            "completed_date",
            "status_current",
            "total_job_valuation",
            "contractor_company_name",
            "link",
        ),
        base_where="work_class = 'Demolition'",
        date_column="issue_date",
        search_columns=(
            "description",
            "permit_location",
            "contractor_company_name",
            "permit_class",
        ),
        contractor_columns=("contractor_company_name",),
        address_columns=("permit_location",),
        zip_column="original_zip",
        portal_url="https://data.austintexas.gov/d/3syk-w9eu",
    ),
    "seattle": _FeedSpec(
        id="seattle",
        label="Seattle, WA",
        agency="Seattle Department of Construction and Inspections",
        state="WA",
        default_city="Seattle",
        record_kind="demolition_permit",
        host="data.seattle.gov",
        allowed_hosts=("data.seattle.gov",),
        dataset="76t5-zqzr",
        select_columns=(
            "permitnum",
            "permitclass",
            "permitclassmapped",
            "description",
            "applieddate",
            "issueddate",
            "completeddate",
            "statuscurrent",
            "originaladdress1",
            "originalzip",
            "estprojectcost",
            "housingunitsremoved",
            "contractorcompanyname",
            "link",
        ),
        base_where="permittypemapped = 'Demolition'",
        date_column="issueddate",
        search_columns=("description", "originaladdress1", "contractorcompanyname", "permitclass"),
        contractor_columns=("contractorcompanyname",),
        address_columns=("originaladdress1",),
        zip_column="originalzip",
        portal_url="https://data.seattle.gov/d/76t5-zqzr",
    ),
    "new-york": _FeedSpec(
        id="new-york",
        label="New York City, NY",
        agency="NYC Department of Buildings (DOB NOW)",
        state="NY",
        default_city="New York",
        record_kind="demolition_permit",
        host="data.cityofnewyork.us",
        allowed_hosts=("data.cityofnewyork.us",),
        dataset="rbx6-tga4",
        select_columns=(
            "work_permit",
            "job_filing_number",
            "permit_status",
            "filing_reason",
            "house_no",
            "street_name",
            "borough",
            "zip_code",
            "issued_date",
            "expired_date",
            "estimated_job_costs",
            "job_description",
            "applicant_business_name",
            "owner_business_name",
        ),
        base_where="work_type = 'Full Demolition'",
        date_column="issued_date",
        search_columns=(
            "job_description",
            "street_name",
            "applicant_business_name",
            "owner_business_name",
        ),
        contractor_columns=("applicant_business_name",),
        address_columns=("street_name",),
        zip_column="zip_code",
        portal_url="https://data.cityofnewyork.us/d/rbx6-tga4",
    ),
    "new-orleans": _FeedSpec(
        id="new-orleans",
        label="New Orleans, LA",
        agency="City of New Orleans Department of Safety and Permits",
        state="LA",
        default_city="New Orleans",
        record_kind="demolition_permit",
        host="data.nola.gov",
        allowed_hosts=("data.nola.gov",),
        dataset="rcm3-fn58",
        select_columns=(
            "numstring",
            "type",
            "address",
            "description",
            "filingdate",
            "issuedate",
            "currentstatus",
            "contractors",
            "constrval",
            "bldgarea",
        ),
        base_where="code = 'DEMO'",
        date_column="issuedate",
        search_columns=("description", "address", "contractors"),
        contractor_columns=("contractors",),
        address_columns=("address",),
        zip_column=None,
        portal_url="https://data.nola.gov/d/rcm3-fn58",
    ),
    "san-francisco": _FeedSpec(
        id="san-francisco",
        label="San Francisco, CA",
        agency="San Francisco Department of Building Inspection",
        state="CA",
        default_city="San Francisco",
        record_kind="demolition_permit",
        host="data.sf.gov",
        allowed_hosts=("data.sf.gov", "data.sfgov.org"),
        dataset="i98e-djp9",
        select_columns=(
            "permit_number",
            "status",
            "filed_date",
            "issued_date",
            "completed_date",
            "street_number",
            "street_name",
            "street_suffix",
            "zipcode",
            "description",
            "estimated_cost",
            "existing_use",
            "number_of_existing_stories",
        ),
        base_where="permit_type = '6'",
        date_column="filed_date",
        search_columns=("description", "street_name", "existing_use"),
        contractor_columns=(),
        address_columns=("street_name",),
        zip_column="zipcode",
        portal_url="https://data.sf.gov/d/i98e-djp9",
    ),
}


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = _EMAIL_RE.sub("", str(value))
    text = " ".join(text.split())
    if not text or text.upper() in ("NA", "N/A", "NONE", "NULL", "-"):
        return None
    return text


def _iso_date(value: object) -> str | None:
    text = _clean(value)
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        year = int(text[:4])
        return text[:10] if 1900 <= year <= 2100 else None
    return None


def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip().replace(",", "").lstrip("$")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _extract_url(value: object) -> str | None:
    if isinstance(value, dict):
        url = _clean(value.get("url"))
        return url if url and url.startswith(("https://", "http://")) else None
    text = _clean(value)
    return text if text and text.startswith(("https://", "http://")) else None


def _soql_quote(text: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()
    return cleaned.replace("'", "''")


def _normalize_state(value: str) -> str | None:
    cleaned = " ".join(re.findall(r"[a-z]+", value.casefold()))
    code = US_STATES.get(cleaned) or cleaned.replace(" ", "").upper()
    return code if code in STATE_CODES else None


class DemolitionPermitSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Search official US asbestos/demolition notifications and city wrecking permits."""

    jurisdiction: DemolitionJurisdiction | None = Field(
        default=None,
        description=(
            "Specific register to query: missouri, chicago-asbestos, cook-county, chicago, "
            "austin, seattle, new-york, new-orleans, or san-francisco. Leave blank to query "
            "by state or across the default asbestos/demolition feeds."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description=(
            "Optional US state code or name (supported directly: MO, IL, TX, WA, NY, LA, CA)."
        ),
    )
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Keyword filter on description, address, contractor, or facility type.",
    )
    contractor: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Demolition or abatement contractor company name substring.",
    )
    address: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Street address substring.",
    )
    zip_code: str | None = Field(
        default=None,
        pattern=r"^\d{5}$",
        description="Five-digit ZIP code filter (where the jurisdiction publishes ZIP codes).",
    )
    issued_since: str | None = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Return records dated on or after YYYY-MM-DD.",
    )
    issued_before: str | None = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Return records dated on or before YYYY-MM-DD.",
    )
    asbestos_only: bool = Field(
        default=False,
        description="When true, query only asbestos/NESHAP demolition notification feeds.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Maximum records to return.")
    offset: int = Field(default=0, ge=0, le=5_000, description="Records to skip for paging.")

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _normalize_state(value)
        if code is None:
            raise ValueError(f"Unknown US state: {value!r}")
        return code

    @model_validator(mode="after")
    def _check_dates(self) -> DemolitionPermitSearchInput:
        if self.issued_since and self.issued_before and self.issued_since > self.issued_before:
            raise ValueError("issued_since cannot be after issued_before")
        return self


def _chicago_contractor(row: Mapping[str, Any]) -> str | None:
    found: list[str] = []
    for idx in range(1, 6):
        role = (_clean(row.get(f"contact_{idx}_type")) or "").upper()
        name = _clean(row.get(f"contact_{idx}_name"))
        if name and "CONTRACT" in role and "OWNER" not in role and "ARCHITECT" not in role:
            if name not in found:
                found.append(name)
    return "; ".join(found[:3]) if found else None


def _normalize_row(spec: _FeedSpec, row: Mapping[str, Any]) -> dict[str, JsonValue]:
    if spec.id == "missouri":
        asbestos_parts = [
            p
            for p in (_clean(row.get("asbestostype")), _clean(row.get("asbestos_quantity")))
            if p and p.casefold() != "none"
        ]
        record: dict[str, JsonValue] = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("demo_project")),
            "address": _clean(row.get("address")),
            "city": _clean(row.get("city")),
            "county": _clean(row.get("county")),
            "state": spec.state,
            "zip_code": (_clean(row.get("zip")) or "")[:5] or None,
            "contractor": _clean(row.get("demolition_contractor")),
            "work_description": " — ".join(
                p
                for p in (
                    _clean(row.get("projectsite")),
                    _clean(row.get("presentuse")),
                    _clean(row.get("comments")),
                )
                if p
            )
            or None,
            "asbestos_info": "; ".join(asbestos_parts) if asbestos_parts else None,
            "filed_date": _iso_date(row.get("demo_date_recieved")),
            "start_date": _iso_date(row.get("demo_start_date")),
            "end_date": _iso_date(row.get("demo_complete")),
            "record_url": spec.portal_url,
        }
    elif spec.id == "chicago-asbestos":
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("application_id")),
            "status": _clean(row.get("notification_type")),
            "address": _clean(row.get("address")),
            "city": spec.default_city,
            "state": spec.state,
            "contractor": _clean(row.get("owner_applicant")),
            "work_description": _clean(row.get("comment")),
            "start_date": _iso_date(row.get("start_date")),
            "end_date": _iso_date(row.get("end_date")),
            "record_url": spec.portal_url,
        }
    elif spec.id == "cook-county":
        desc_parts = [
            p
            for p in (
                _clean(row.get("project_type")),
                _clean(row.get("facility_type")),
                _clean(row.get("facility_present")),
            )
            if p
        ]
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("permit_number")),
            "status": _clean(row.get("permit_status")),
            "address": _clean(row.get("address")),
            "city": _clean(row.get("city")),
            "state": spec.state,
            "zip_code": (_clean(row.get("zip_code")) or "")[:5] or None,
            "contractor": _clean(row.get("contractor")),
            "work_description": " — ".join(desc_parts) if desc_parts else None,
            "issued_date": _iso_date(row.get("permit_approved_date")),
            "start_date": _iso_date(row.get("project_start_date")),
            "end_date": _iso_date(row.get("project_end_date")),
            "record_url": spec.portal_url,
        }
    elif spec.id == "chicago":
        street = " ".join(
            p
            for p in (
                _clean(row.get("street_number")),
                _clean(row.get("street_direction")),
                _clean(row.get("street_name")),
            )
            if p
        )
        cost = _as_float(row.get("reported_cost"))
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("permit_")),
            "status": _clean(row.get("permit_status")),
            "address": street or None,
            "city": spec.default_city,
            "state": spec.state,
            "contractor": _chicago_contractor(row),
            "work_description": _clean(row.get("work_description")),
            "estimated_cost_usd": round(cost, 2) if cost is not None and cost > 0 else None,
            "filed_date": _iso_date(row.get("application_start_date")),
            "issued_date": _iso_date(row.get("issue_date")),
            "record_url": spec.portal_url,
        }
    elif spec.id == "austin":
        cost = _as_float(row.get("total_job_valuation"))
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("permit_number")),
            "status": _clean(row.get("status_current")),
            "address": _clean(row.get("permit_location")),
            "city": spec.default_city,
            "state": spec.state,
            "zip_code": (_clean(row.get("original_zip")) or "")[:5] or None,
            "contractor": _clean(row.get("contractor_company_name")),
            "work_description": _clean(row.get("description")) or _clean(row.get("permit_class")),
            "estimated_cost_usd": round(cost, 2) if cost is not None and cost > 0 else None,
            "filed_date": _iso_date(row.get("applieddate")),
            "issued_date": _iso_date(row.get("issue_date")),
            "end_date": _iso_date(row.get("completed_date")),
            "record_url": _extract_url(row.get("link")) or spec.portal_url,
        }
    elif spec.id == "seattle":
        cost = _as_float(row.get("estprojectcost"))
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("permitnum")),
            "status": _clean(row.get("statuscurrent")),
            "address": _clean(row.get("originaladdress1")),
            "city": spec.default_city,
            "state": spec.state,
            "zip_code": (_clean(row.get("originalzip")) or "")[:5] or None,
            "contractor": _clean(row.get("contractorcompanyname")),
            "work_description": _clean(row.get("description")) or _clean(row.get("permitclass")),
            "estimated_cost_usd": round(cost, 2) if cost is not None and cost > 0 else None,
            "filed_date": _iso_date(row.get("applieddate")),
            "issued_date": _iso_date(row.get("issueddate")),
            "end_date": _iso_date(row.get("completeddate")),
            "record_url": _extract_url(row.get("link")) or spec.portal_url,
        }
    elif spec.id == "new-york":
        street = " ".join(
            p for p in (_clean(row.get("house_no")), _clean(row.get("street_name"))) if p
        )
        borough = _clean(row.get("borough"))
        cost = _as_float(row.get("estimated_job_costs"))
        permit_no = _clean(row.get("work_permit"))
        if permit_no and "not yet issued" in permit_no.casefold():
            permit_no = _clean(row.get("job_filing_number")) or permit_no
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": permit_no,
            "status": _clean(row.get("permit_status")),
            "address": street or None,
            "city": borough.title() if borough else spec.default_city,
            "state": spec.state,
            "zip_code": (_clean(row.get("zip_code")) or "")[:5] or None,
            "contractor": _clean(row.get("applicant_business_name")),
            "owner_entity": _clean(row.get("owner_business_name")),
            "work_description": _clean(row.get("job_description")),
            "estimated_cost_usd": round(cost, 2) if cost is not None and cost > 0 else None,
            "issued_date": _iso_date(row.get("issued_date")),
            "end_date": _iso_date(row.get("expired_date")),
            "record_url": spec.portal_url,
        }
    elif spec.id == "new-orleans":
        cost = _as_float(row.get("constrval"))
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("numstring")),
            "status": _clean(row.get("currentstatus")),
            "address": _clean(row.get("address")),
            "city": spec.default_city,
            "state": spec.state,
            "contractor": _clean(row.get("contractors")),
            "work_description": _clean(row.get("description")) or _clean(row.get("type")),
            "estimated_cost_usd": round(cost, 2) if cost is not None and cost > 0 else None,
            "filed_date": _iso_date(row.get("filingdate")),
            "issued_date": _iso_date(row.get("issuedate")),
            "record_url": spec.portal_url,
        }
    else:  # san-francisco
        street = " ".join(
            p
            for p in (
                _clean(row.get("street_number")),
                _clean(row.get("street_name")),
                _clean(row.get("street_suffix")),
            )
            if p
        )
        cost = _as_float(row.get("estimated_cost"))
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "agency": spec.agency,
            "record_kind": spec.record_kind,
            "permit_number": _clean(row.get("permit_number")),
            "status": _clean(row.get("status")),
            "address": street or None,
            "city": spec.default_city,
            "state": spec.state,
            "zip_code": (_clean(row.get("zipcode")) or "")[:5] or None,
            "work_description": _clean(row.get("description")) or _clean(row.get("existing_use")),
            "estimated_cost_usd": round(cost, 2) if cost is not None and cost > 0 else None,
            "filed_date": _iso_date(row.get("filed_date")),
            "issued_date": _iso_date(row.get("issued_date")),
            "end_date": _iso_date(row.get("completed_date")),
            "record_url": spec.portal_url,
        }
    return {k: v for k, v in record.items() if v is not None}


def _build_where(spec: _FeedSpec, options: DemolitionPermitSearchInput) -> str | None:
    clauses: list[str] = []
    if spec.base_where:
        clauses.append(f"({spec.base_where})")
    if options.query and spec.search_columns:
        token = _soql_quote(options.query).upper()
        or_bits = [f"upper({col}) like '%{token}%'" for col in spec.search_columns]
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if options.contractor and spec.contractor_columns:
        token = _soql_quote(options.contractor).upper()
        or_bits = [f"upper({col}) like '%{token}%'" for col in spec.contractor_columns]
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if options.address and spec.address_columns:
        token = _soql_quote(options.address).upper()
        or_bits = [f"upper({col}) like '%{token}%'" for col in spec.address_columns]
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if options.zip_code and spec.zip_column:
        clauses.append(f"starts_with({spec.zip_column}, '{_soql_quote(options.zip_code)}')")
    if options.issued_since:
        clauses.append(f"{spec.date_column} >= '{options.issued_since}T00:00:00.000'")
    if options.issued_before:
        clauses.append(f"{spec.date_column} <= '{options.issued_before}T23:59:59.999'")
    else:
        # Exclude publisher typo dates far in the future (for example, year 3026 or 9820).
        clauses.append(
            f"({spec.date_column} IS NULL OR {spec.date_column} <= '2035-12-31T23:59:59')"
        )
    return " AND ".join(clauses) if clauses else None


def _sort_key(record: Mapping[str, JsonValue]) -> str:
    for key in ("issued_date", "start_date", "filed_date"):
        val = record.get(key)
        if isinstance(val, str) and _DATE_RE.match(val):
            return val
    return ""


class CityDemolitionPermitsAdapter(SourceAdapter):
    provider_id = "city-demolition-permits"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US Demolition Permits & Asbestos Notices",
            description=(
                "Official zero-key asbestos/demolition notifications and city wrecking permits "
                "across nine US registers: Missouri DNR statewide asbestos/demolition notices, "
                "Chicago DOE asbestos/demolition notices, Cook County IL asbestos & demolition "
                "permits, plus demolition permits in Chicago, Austin, Seattle, New York City, "
                "New Orleans and San Francisco."
            ),
            homepage="https://dnr.mo.gov/air/business-industry/asbestos",
            license="Public open data of each participating state, county and city agency.",
            attribution=(
                "Missouri DNR; Chicago CDPH/DOB; Cook County DES; Austin DSD; Seattle SDCI; "
                "NYC DOB NOW; New Orleans Safety & Permits; San Francisco DBI"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="permits.search",
                    summary=(
                        "Search asbestos demolition notifications and city wrecking/demolition "
                        "permits by jurisdiction, state, keyword, contractor, address, ZIP code "
                        "or date range."
                    ),
                    input_model=DemolitionPermitSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"permits.search"}

    def _select_feeds(self, options: DemolitionPermitSearchInput) -> list[_FeedSpec]:
        if options.jurisdiction:
            return [FEEDS[options.jurisdiction]]
        if options.state:
            ids = _STATE_TO_JURISDICTIONS.get(options.state, ())
            if options.asbestos_only:
                ids = tuple(j for j in ids if j in _ASBESTOS_JURISDICTIONS)
            return [FEEDS[j] for j in ids]
        ids = _ASBESTOS_JURISDICTIONS if options.asbestos_only else _DEFAULT_JURISDICTIONS
        return [FEEDS[j] for j in ids]

    async def _fetch_feed(
        self, spec: _FeedSpec, options: DemolitionPermitSearchInput, per_feed_limit: int
    ) -> tuple[list[dict[str, JsonValue]], str]:
        if options.contractor and not spec.contractor_columns:
            return [], spec.portal_url
        if options.zip_code and not spec.zip_column:
            return [], spec.portal_url
        where = _build_where(spec, options)
        params: dict[str, str | int] = {
            "$select": ",".join(spec.select_columns),
            "$order": f"{spec.date_column} DESC NULL LAST",
            "$limit": per_feed_limit,
        }
        if options.jurisdiction:
            params["$offset"] = options.offset
        if where:
            params["$where"] = where
        url = f"https://{spec.host}/resource/{spec.dataset}.json"
        result = await self._http.get(
            url,
            allowed_hosts=spec.allowed_hosts,
            params=params,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.provider_id)
        payload = result.json()
        if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
            raise UpstreamError(f"{spec.label} did not return a JSON array of records")
        return [_normalize_row(spec, cast(Mapping[str, Any], row)) for row in payload], result.url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "permits.search" or not isinstance(
            options, DemolitionPermitSearchInput
        ):
            raise UpstreamError(f"Unsupported capability: {capability_id}")

        feeds = self._select_feeds(options)
        if not feeds:
            return AdapterResult(
                data={
                    "permits": [],
                    "returned": 0,
                    "jurisdictions_queried": [],
                    "supported_jurisdictions": list(FEEDS.keys()),
                    "note": (
                        f"No direct zero-key demolition or asbestos notification feed is "
                        f"configured for state {options.state}. Supported states: "
                        f"{', '.join(sorted(_STATE_TO_JURISDICTIONS))}."
                    ),
                },
                source_urls=[FEEDS["missouri"].portal_url],
                page=Page(total=0),
                primitives=[],
                license="Public open data of each participating state, county and city agency.",
                attribution=self.describe().attribution,
            )

        single = len(feeds) == 1 and options.jurisdiction is not None
        per_feed_limit = options.limit if single else min(options.offset + options.limit, 100)
        outcomes = await asyncio.gather(
            *(self._fetch_feed(spec, options, per_feed_limit) for spec in feeds),
            return_exceptions=True,
        )

        records: list[dict[str, JsonValue]] = []
        source_urls: list[str] = []
        warnings: list[str] = []
        errors: list[BaseException] = []
        for spec, outcome in zip(feeds, outcomes, strict=True):
            if isinstance(outcome, BaseException):
                errors.append(outcome)
                warnings.append(f"{spec.id}: {outcome}")
                continue
            rows, url = outcome
            records.extend(rows)
            source_urls.append(url)

        note_errors(errors)
        if errors and len(errors) == len(feeds):
            first = errors[0]
            if isinstance(first, UpstreamError):
                raise first
            raise UpstreamError(f"All demolition permit feeds failed: {first}") from first

        if not single:
            records.sort(key=_sort_key, reverse=True)
            shown = records[options.offset : options.offset + options.limit]
            has_more = len(records) > options.offset + options.limit
        else:
            shown = records[: options.limit]
            has_more = len(records) == options.limit

        next_cursor = str(options.offset + len(shown)) if has_more and shown else None
        primitives: list[Primitive] = []
        for idx, rec in enumerate(shown):
            permit_no = str(rec.get("permit_number") or idx)
            jurisdiction = str(rec.get("jurisdiction") or "us")
            entity = str(rec.get("contractor") or rec.get("address") or f"Demolition {permit_no}")
            summary_parts = [
                str(rec[k])
                for k in ("jurisdiction_label", "address", "status")
                if rec.get(k)
            ]
            primitives.append(
                Filing(
                    id=f"{self.provider_id}:{jurisdiction}:{permit_no}:{idx}",
                    provider=self.provider_id,
                    title=f"{entity} — {permit_no}",
                    entity_name=entity,
                    form_type=str(rec.get("record_kind") or "demolition_permit"),
                    accession_number=permit_no,
                    url=str(rec.get("record_url") or FEEDS["chicago"].portal_url),
                    summary=" · ".join(summary_parts) if summary_parts else None,
                    attributes=rec,
                )
            )

        return AdapterResult(
            data={
                "permits": cast(JsonValue, shown),
                "returned": len(shown),
                "offset": options.offset,
                "jurisdictions_queried": [spec.id for spec in feeds],
                "supported_jurisdictions": list(FEEDS.keys()),
                **({"warnings": cast(JsonValue, warnings)} if warnings else {}),
                "note": (
                    "Official state/county asbestos demolition notifications and city demolition "
                    "permits. Personal contact names, phones and emails are omitted. States "
                    "outside MO, IL, TX, WA, NY, LA and CA are not covered directly yet."
                ),
            },
            source_urls=source_urls or [feeds[0].portal_url],
            partial=bool(errors),
            page=Page(next_cursor=next_cursor),
            primitives=primitives,
            license="Public open data of each participating state, county and city agency.",
            attribution=self.describe().attribution,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    del settings
    return [CityDemolitionPermitsAdapter(http)]
