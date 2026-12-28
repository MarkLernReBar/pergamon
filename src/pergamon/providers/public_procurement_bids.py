"""US state, county and city public procurement bids, solicitations and contracts.

Reads seven live zero-key official Socrata procurement portals with server-side filtering and
strict column projection so buyer emails, personal contact names and direct phone numbers are
never requested or returned:

- **New York City (`new-york-city`)** — City Record Online Procurement Solicitations & Notices
- **Los Angeles (`los-angeles`)** — RAMP Open Bid Opportunities (City & County of LA)
- **Delaware (`delaware`)** — State of Delaware Open Bids
- **Montgomery County, MD (`montgomery-county-md`)** — County Solicitations (RFPs/IFBs)
- **Baton Rouge, LA (`baton-rouge`)** — City-Parish Bid Openings & Results
- **Illinois (`illinois`)** — Capital Development Board Future Solicitations
- **Chicago (`chicago`)** — Municipal Contracts & Award Schedule (for awards / expirations)
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success, note_errors
from pergamon.primitives import Document, Primitive
from pergamon.providers.base import SourceAdapter

ProcurementJurisdiction = Literal[
    "new-york-city",
    "los-angeles",
    "delaware",
    "montgomery-county-md",
    "baton-rouge",
    "illinois",
    "chicago",
]
NoticeKind = Literal["solicitation", "award", "all"]

_TIMEOUT_SECONDS = 25.0
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SOLICITATION_FEEDS: tuple[ProcurementJurisdiction, ...] = (
    "new-york-city",
    "los-angeles",
    "delaware",
    "montgomery-county-md",
    "baton-rouge",
    "illinois",
)
_STATE_TO_JURISDICTIONS: dict[str, tuple[ProcurementJurisdiction, ...]] = {
    "NY": ("new-york-city",),
    "CA": ("los-angeles",),
    "DE": ("delaware",),
    "MD": ("montgomery-county-md",),
    "LA": ("baton-rouge",),
    "IL": ("illinois", "chicago"),
}


@dataclass(frozen=True, slots=True)
class _BidFeedSpec:
    id: ProcurementJurisdiction
    label: str
    portal_name: str
    state: str
    host: str
    dataset: str
    select_columns: tuple[str, ...]
    base_where: str | None
    order_column: str
    posted_column: str | None
    due_column: str | None
    search_columns: tuple[str, ...]
    agency_column: str | None
    supports_solicitations: bool
    supports_awards: bool
    portal_url: str


FEEDS: dict[ProcurementJurisdiction, _BidFeedSpec] = {
    "new-york-city": _BidFeedSpec(
        id="new-york-city",
        label="New York City, NY",
        portal_name="NYC City Record Online (CROL)",
        state="NY",
        host="data.cityofnewyork.us",
        dataset="dg92-zbpx",
        select_columns=(
            "request_id",
            "pin",
            "short_title",
            "agency_name",
            "type_of_notice_description",
            "category_description",
            "selection_method_description",
            "start_date",
            "end_date",
            "due_date",
            "contract_amount",
            "vendor_name",
            "additional_description_1",
        ),
        base_where="section_name = 'Procurement'",
        order_column="start_date",
        posted_column="start_date",
        due_column="due_date",
        search_columns=("short_title", "category_description", "additional_description_1"),
        agency_column="agency_name",
        supports_solicitations=True,
        supports_awards=True,
        portal_url="https://data.cityofnewyork.us/d/dg92-zbpx",
    ),
    "los-angeles": _BidFeedSpec(
        id="los-angeles",
        label="Los Angeles, CA",
        portal_name="Los Angeles RAMP Open Bid Opportunities",
        state="CA",
        host="data.lacity.org",
        dataset="hf3r-utnq",
        select_columns=(
            "rampid",
            "title",
            "stagename",
            "category",
            "type",
            "department",
            "bidpost",
            "closedate",
            "url",
        ),
        base_where=None,
        order_column="bidpost",
        posted_column="bidpost",
        due_column="closedate",
        search_columns=("title", "category", "type", "department"),
        agency_column="department",
        supports_solicitations=True,
        supports_awards=False,
        portal_url="https://data.lacity.org/d/hf3r-utnq",
    ),
    "delaware": _BidFeedSpec(
        id="delaware",
        label="State of Delaware",
        portal_name="Delaware Open Bids",
        state="DE",
        host="data.delaware.gov",
        dataset="2hnj-zwix",
        select_columns=(
            "contractnumber",
            "contracttitle",
            "agencycode",
            "opendate",
            "deadlinedate",
            "unspsc",
            "bidurl",
        ),
        base_where=None,
        order_column="deadlinedate",
        posted_column="opendate",
        due_column="deadlinedate",
        search_columns=("contracttitle", "contractnumber", "unspsc"),
        agency_column="agencycode",
        supports_solicitations=True,
        supports_awards=False,
        portal_url="https://data.delaware.gov/d/2hnj-zwix",
    ),
    "montgomery-county-md": _BidFeedSpec(
        id="montgomery-county-md",
        label="Montgomery County, MD",
        portal_name="Montgomery County Solicitations",
        state="MD",
        host="data.montgomerycountymd.gov",
        dataset="eeq6-nnwe",
        select_columns=(
            "number",
            "description",
            "type",
            "status",
            "department",
            "issuancedate",
            "closingdate",
            "construction",
        ),
        base_where=None,
        order_column="issuancedate",
        posted_column="issuancedate",
        due_column="closingdate",
        search_columns=("description", "type", "department"),
        agency_column="department",
        supports_solicitations=True,
        supports_awards=False,
        portal_url="https://data.montgomerycountymd.gov/d/eeq6-nnwe",
    ),
    "baton-rouge": _BidFeedSpec(
        id="baton-rouge",
        label="Baton Rouge, LA",
        portal_name="City-Parish of Baton Rouge Bid Openings",
        state="LA",
        host="data.brla.gov",
        dataset="u9zk-8nix",
        select_columns=(
            "unique_id",
            "description",
            "department_name",
            "division_name",
            "bid_date",
            "bid_time",
            "note",
        ),
        base_where=None,
        order_column="bid_date",
        posted_column=None,
        due_column="bid_date",
        search_columns=("description", "department_name", "division_name", "note"),
        agency_column="department_name",
        supports_solicitations=True,
        supports_awards=False,
        portal_url="https://data.brla.gov/d/u9zk-8nix",
    ),
    "illinois": _BidFeedSpec(
        id="illinois",
        label="State of Illinois",
        portal_name="Illinois Capital Development Board Future Solicitations",
        state="IL",
        host="illinois-edp.data.socrata.com",
        dataset="6rb8-ntpm",
        select_columns=(
            "project_number",
            "description",
            "location_name",
            "approximate_cost",
            "estimated_bid_date",
            "architect_engineer",
        ),
        base_where=None,
        order_column="estimated_bid_date",
        posted_column=None,
        due_column="estimated_bid_date",
        search_columns=("description", "location_name", "architect_engineer"),
        agency_column="location_name",
        supports_solicitations=True,
        supports_awards=False,
        portal_url="https://illinois-edp.data.socrata.com/d/6rb8-ntpm",
    ),
    "chicago": _BidFeedSpec(
        id="chicago",
        label="Chicago, IL",
        portal_name="City of Chicago Contracts",
        state="IL",
        host="data.cityofchicago.org",
        dataset="rsxa-ify5",
        select_columns=(
            "purchase_order_contract_number",
            "specification_number",
            "purchase_order_description",
            "department",
            "vendor_name",
            "award_amount",
            "approval_date",
            "start_date",
            "end_date",
            "procurement_type",
            "contract_pdf",
        ),
        base_where=None,
        order_column="approval_date",
        posted_column="approval_date",
        due_column="end_date",
        search_columns=("purchase_order_description", "vendor_name", "procurement_type"),
        agency_column="department",
        supports_solicitations=False,
        supports_awards=True,
        portal_url="https://data.cityofchicago.org/d/rsxa-ify5",
    ),
}


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = _EMAIL_RE.sub("", str(value))
    text = " ".join(text.split())
    if not text or text.upper() in ("NA", "N/A", "NONE", "NULL", "."):
        return None
    return text


def _iso_date(value: object) -> str | None:
    text = _clean(value)
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        year = int(text[:4])
        return text[:10] if 1990 <= year <= 2100 else None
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


class ProcurementBidSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Search public US state, county and city solicitations, RFPs, open bids and contracts."""

    jurisdiction: ProcurementJurisdiction | None = Field(
        default=None,
        description=(
            "Specific portal to query: new-york-city, los-angeles, delaware, "
            "montgomery-county-md, baton-rouge, illinois, or chicago. Leave blank to search "
            "by state or across all live open-bid portals."
        ),
    )
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=40,
        description="Optional US state code or name (direct portals: NY, CA, DE, MD, LA, IL).",
    )
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Keyword filter on solicitation title, description, or category "
            "(for example, janitorial or software)."
        ),
    )
    agency: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Buying department or agency name substring.",
    )
    notice_type: NoticeKind = Field(
        default="solicitation",
        description="solicitation (open bids/RFPs, default), award (contract awards), or all.",
    )
    open_only: bool = Field(
        default=False,
        description="When true, keep solicitations whose due/closing date is today or later.",
    )
    posted_since: str | None = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Return notices posted on or after YYYY-MM-DD.",
    )
    due_after: str | None = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="Return notices with a bid due or contract end date on or after YYYY-MM-DD.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Maximum notices to return.")
    offset: int = Field(default=0, ge=0, le=5_000, description="Notices to skip for paging.")

    @field_validator("state")
    @classmethod
    def _validate_state(cls, value: str | None) -> str | None:
        if value is None:
            return None
        code = _normalize_state(value)
        if code is None:
            raise ValueError(f"Unknown US state: {value!r}")
        return code


def _normalize_row(spec: _BidFeedSpec, row: Mapping[str, Any]) -> dict[str, JsonValue]:
    if spec.id == "new-york-city":
        raw_type = _clean(row.get("type_of_notice_description")) or "Procurement"
        kind = "award" if "award" in raw_type.casefold() else "solicitation"
        amount = _as_float(row.get("contract_amount"))
        desc = _clean(row.get("additional_description_1"))
        record: dict[str, JsonValue] = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "state": spec.state,
            "portal": spec.portal_name,
            "solicitation_id": _clean(row.get("pin")) or _clean(row.get("request_id")),
            "title": _clean(row.get("short_title")),
            "description": desc[:400] if desc else None,
            "agency": _clean(row.get("agency_name")),
            "notice_type": kind,
            "notice_subtype": raw_type,
            "procurement_method": _clean(row.get("selection_method_description")),
            "category": _clean(row.get("category_description")),
            "posted_date": _iso_date(row.get("start_date")),
            "due_date": _iso_date(row.get("due_date")),
            "end_date": _iso_date(row.get("end_date")),
            "estimated_value_usd": round(amount, 2) if amount is not None and amount > 0 else None,
            "vendor_name": _clean(row.get("vendor_name")) if kind == "award" else None,
            "url": spec.portal_url,
        }
    elif spec.id == "los-angeles":
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "state": spec.state,
            "portal": spec.portal_name,
            "solicitation_id": _clean(row.get("rampid")),
            "title": _clean(row.get("title")),
            "agency": _clean(row.get("department")),
            "notice_type": "solicitation",
            "procurement_method": _clean(row.get("type")),
            "category": _clean(row.get("category")),
            "status": _clean(row.get("stagename")),
            "posted_date": _iso_date(row.get("bidpost")),
            "due_date": _iso_date(row.get("closedate")),
            "url": _extract_url(row.get("url")) or spec.portal_url,
        }
    elif spec.id == "delaware":
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "state": spec.state,
            "portal": spec.portal_name,
            "solicitation_id": _clean(row.get("contractnumber")),
            "title": _clean(row.get("contracttitle")),
            "agency": _clean(row.get("agencycode")),
            "notice_type": "solicitation",
            "category": _clean(row.get("unspsc")),
            "status": "Open",
            "posted_date": _iso_date(row.get("opendate")),
            "due_date": _iso_date(row.get("deadlinedate")),
            "url": _extract_url(row.get("bidurl")) or spec.portal_url,
        }
    elif spec.id == "montgomery-county-md":
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "state": spec.state,
            "portal": spec.portal_name,
            "solicitation_id": _clean(row.get("number")),
            "title": _clean(row.get("description")),
            "agency": _clean(row.get("department")),
            "notice_type": "solicitation",
            "procurement_method": _clean(row.get("type")),
            "status": _clean(row.get("status")),
            "posted_date": _iso_date(row.get("issuancedate")),
            "due_date": _iso_date(row.get("closingdate")),
            "url": spec.portal_url,
        }
    elif spec.id == "baton-rouge":
        agency = " — ".join(
            p
            for p in (_clean(row.get("department_name")), _clean(row.get("division_name")))
            if p
        )
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "state": spec.state,
            "portal": spec.portal_name,
            "solicitation_id": _clean(row.get("unique_id")),
            "title": _clean(row.get("description")),
            "description": _clean(row.get("note")),
            "agency": agency or None,
            "notice_type": "solicitation",
            "due_date": _iso_date(row.get("bid_date")),
            "url": spec.portal_url,
        }
    elif spec.id == "illinois":
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "state": spec.state,
            "portal": spec.portal_name,
            "solicitation_id": _clean(row.get("project_number")),
            "title": _clean(row.get("description")),
            "agency": _clean(row.get("location_name")) or "Illinois Capital Development Board",
            "notice_type": "solicitation",
            "status": "Upcoming",
            "due_date": _iso_date(row.get("estimated_bid_date")),
            "estimated_value_text": _clean(row.get("approximate_cost")),
            "url": spec.portal_url,
        }
    else:  # chicago contracts
        amount = _as_float(row.get("award_amount"))
        record = {
            "jurisdiction": spec.id,
            "jurisdiction_label": spec.label,
            "state": spec.state,
            "portal": spec.portal_name,
            "solicitation_id": (
                _clean(row.get("specification_number"))
                or _clean(row.get("purchase_order_contract_number"))
            ),
            "title": _clean(row.get("purchase_order_description")),
            "agency": _clean(row.get("department")),
            "notice_type": "award",
            "procurement_method": _clean(row.get("procurement_type")),
            "posted_date": _iso_date(row.get("approval_date")),
            "start_date": _iso_date(row.get("start_date")),
            "end_date": _iso_date(row.get("end_date")),
            "estimated_value_usd": round(amount, 2) if amount is not None and amount > 0 else None,
            "vendor_name": _clean(row.get("vendor_name")),
            "url": _extract_url(row.get("contract_pdf")) or spec.portal_url,
        }
    return {k: v for k, v in record.items() if v is not None}


def _build_where(spec: _BidFeedSpec, options: ProcurementBidSearchInput, today: str) -> str | None:
    clauses: list[str] = []
    if spec.base_where:
        clauses.append(f"({spec.base_where})")
    if spec.id == "new-york-city":
        if options.notice_type == "solicitation":
            clauses.append("type_of_notice_description = 'Solicitation'")
        elif options.notice_type == "award":
            clauses.append("type_of_notice_description LIKE '%Award%'")
    if options.query and spec.search_columns:
        token = _soql_quote(options.query).upper()
        or_bits = [f"upper({col}) like '%{token}%'" for col in spec.search_columns]
        clauses.append("(" + " OR ".join(or_bits) + ")")
    if options.agency and spec.agency_column:
        token = _soql_quote(options.agency).upper()
        clauses.append(f"upper({spec.agency_column}) like '%{token}%'")
    if options.posted_since and spec.posted_column:
        clauses.append(f"{spec.posted_column} >= '{options.posted_since}T00:00:00.000'")
    floor_date = options.due_after
    if options.open_only:
        floor_date = max(floor_date, today) if floor_date else today
        if spec.id == "montgomery-county-md":
            clauses.append("status = 'Active'")
    if floor_date and spec.due_column:
        clauses.append(f"{spec.due_column} >= '{floor_date}T00:00:00.000'")
    return " AND ".join(clauses) if clauses else None


def _sort_key(record: Mapping[str, JsonValue]) -> str:
    for key in ("due_date", "posted_date", "end_date"):
        val = record.get(key)
        if isinstance(val, str) and _DATE_RE.match(val):
            return val
    return ""


class PublicProcurementBidsAdapter(SourceAdapter):
    provider_id = "public-procurement-bids"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US Local & State Procurement Bids",
            description=(
                "Open bids, RFPs, solicitations and public contract awards from seven official "
                "zero-key US state, county and city Socrata portals: New York City (CROL), Los "
                "Angeles (RAMP), State of Delaware, Montgomery County (MD), Baton Rouge (LA), "
                "State of Illinois (CDB) and City of Chicago contracts."
            ),
            homepage="https://www.nyc.gov/site/dcas/business/city-record-online.page",
            license="Public open data of each participating state, county and city government.",
            attribution=(
                "NYC City Record Online; LA RAMP; State of Delaware; Montgomery County MD; "
                "City-Parish of Baton Rouge; Illinois CDB; City of Chicago"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="bids.search",
                    summary=(
                        "Search open municipal, county and state procurement bids, RFPs, "
                        "solicitations and contract awards by jurisdiction, state, keyword, "
                        "buying agency or closing date."
                    ),
                    input_model=ProcurementBidSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"bids.search"}

    def _select_feeds(self, options: ProcurementBidSearchInput) -> list[_BidFeedSpec]:
        if options.jurisdiction:
            return [FEEDS[options.jurisdiction]]
        if options.state:
            ids = _STATE_TO_JURISDICTIONS.get(options.state, ())
            specs = [FEEDS[j] for j in ids]
        else:
            specs = (
                [FEEDS[j] for j in _SOLICITATION_FEEDS]
                if options.notice_type == "solicitation"
                else list(FEEDS.values())
            )
        if options.notice_type == "solicitation":
            return [s for s in specs if s.supports_solicitations]
        if options.notice_type == "award":
            return [s for s in specs if s.supports_awards]
        return specs

    async def _fetch_feed(
        self,
        spec: _BidFeedSpec,
        options: ProcurementBidSearchInput,
        today: str,
        per_feed_limit: int,
    ) -> tuple[list[dict[str, JsonValue]], str]:
        where = _build_where(spec, options, today)
        params: dict[str, str | int] = {
            "$select": ",".join(spec.select_columns),
            "$order": f"{spec.order_column} DESC NULL LAST",
            "$limit": per_feed_limit,
        }
        if options.jurisdiction:
            params["$offset"] = options.offset
        if where:
            params["$where"] = where
        url = f"https://{spec.host}/resource/{spec.dataset}.json"
        result = await self._http.get(
            url,
            allowed_hosts=(spec.host,),
            params=params,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.provider_id)
        payload = result.json()
        if not isinstance(payload, list) or not all(isinstance(row, dict) for row in payload):
            raise UpstreamError(f"{spec.portal_name} did not return a JSON array of records")
        return [_normalize_row(spec, cast(Mapping[str, Any], row)) for row in payload], result.url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "bids.search" or not isinstance(options, ProcurementBidSearchInput):
            raise UpstreamError(f"Unsupported capability: {capability_id}")

        feeds = self._select_feeds(options)
        if not feeds:
            return AdapterResult(
                data={
                    "bids": [],
                    "returned": 0,
                    "jurisdictions_queried": [],
                    "supported_jurisdictions": list(FEEDS.keys()),
                    "note": (
                        f"No direct zero-key local/state procurement portal matches state "
                        f"{options.state} and notice_type={options.notice_type}. Supported "
                        f"states: {', '.join(sorted(_STATE_TO_JURISDICTIONS))}."
                    ),
                },
                source_urls=[FEEDS["new-york-city"].portal_url],
                page=Page(total=0),
                primitives=[],
                license="Public open data of each participating state, county and city government.",
                attribution=self.describe().attribution,
            )

        today = datetime.now(UTC).date().isoformat()
        single = len(feeds) == 1 and options.jurisdiction is not None
        per_feed_limit = options.limit if single else min(options.offset + options.limit, 100)
        outcomes = await asyncio.gather(
            *(self._fetch_feed(spec, options, today, per_feed_limit) for spec in feeds),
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
            raise UpstreamError(f"All procurement bid feeds failed: {first}") from first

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
            bid_id = str(rec.get("solicitation_id") or idx)
            jurisdiction = str(rec.get("jurisdiction") or "us")
            title = str(rec.get("title") or f"Solicitation {bid_id}")
            summary_bits = [
                str(rec[k])
                for k in ("jurisdiction_label", "agency", "notice_type", "due_date")
                if rec.get(k)
            ]
            primitives.append(
                Document(
                    id=f"{self.provider_id}:{jurisdiction}:{bid_id}:{idx}",
                    provider=self.provider_id,
                    title=title,
                    url=str(rec.get("url") or FEEDS["new-york-city"].portal_url),
                    summary=" · ".join(summary_bits) if summary_bits else None,
                    identifiers={"solicitation_id": bid_id},
                    attributes=rec,
                )
            )

        return AdapterResult(
            data={
                "bids": cast(JsonValue, shown),
                "returned": len(shown),
                "offset": options.offset,
                "jurisdictions_queried": [spec.id for spec in feeds],
                "supported_jurisdictions": list(FEEDS.keys()),
                **({"warnings": cast(JsonValue, warnings)} if warnings else {}),
                "note": (
                    "Official state, county and city public procurement notices from seven "
                    "zero-key Socrata portals (NY, CA, DE, MD, LA, IL). Buyer emails and "
                    "personal contact fields are never requested or returned. Other US cities "
                    "and states publish bids on separate portals that require logins."
                ),
            },
            source_urls=source_urls or [feeds[0].portal_url],
            partial=bool(errors),
            page=Page(next_cursor=next_cursor),
            primitives=primitives,
            license="Public open data of each participating state, county and city government.",
            attribution=self.describe().attribution,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    del settings
    return [PublicProcurementBidsAdapter(http)]
