from __future__ import annotations

import asyncio
import re
from datetime import date, timedelta
from typing import Annotated, Literal, Self, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.company_names import CANDIDATE_NOTE, MATCHES, WantedName, bare_name, spellings
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Observation
from pergamon.providers.base import EmptyOptions, SourceAdapter
from pergamon.providers.fda_foods import FoodType
from pergamon.providers.fda_foods import companies as recalling_companies
from pergamon.providers.fda_foods import condition as food_condition
from pergamon.providers.fda_foods import matched_by as food_match
from pergamon.providers.federal_suppliers import find_agency
from pergamon.providers.utils import as_list, as_object, optional_int
from pergamon.sec_access import require_contact
from pergamon.sec_filings import (
    older_filing_count,
    older_filings_available,
    recent_filing_rows,
)
from pergamon.sec_financials import (
    SEC_CONCEPT_ROOT,
    SEC_SUBMISSIONS_ROOT,
    SEC_TICKERS_URL,
    SECCompanySearchOptions,
    SECConceptOptions,
    SECFilingsHistoryOptions,
    company_list,
    observation_primitive,
    older_file_listing,
    older_filing_primitives,
    older_filing_rows,
    organization_primitive,
    parse_concept,
    search_companies,
    select_older_file,
)
from pergamon.sec_frames import (
    FRAME_BYTES,
    FRAMES_ROOT,
    RevenueRow,
    SECRevenueScreenOptions,
    join_same_figures,
    one_per_company,
    parse_frame,
)


class StudySearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    page_token: str | None = Field(default=None, max_length=500)


class StudyGetOptions(BaseModel):
    nct_id: str = Field(pattern=r"^[Nn][Cc][Tt]\d{8}$")


class ClinicalTrialsAdapter(SourceAdapter):
    provider_id = "clinicaltrials"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="ClinicalTrials.gov",
            description="Search the ClinicalTrials.gov study registry and retrieve full records.",
            homepage="https://clinicaltrials.gov",
            license="U.S. Government public registry; terms apply",
            attribution="ClinicalTrials.gov / U.S. National Library of Medicine",
            capabilities=(
                CapabilityDescriptor(
                    id="studies.search",
                    summary="Search studies with token pagination.",
                    input_model=StudySearchOptions,
                ),
                CapabilityDescriptor(
                    id="studies.get",
                    summary="Get one full study record by NCT id.",
                    input_model=StudyGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "studies.search":
            return await self._search(cast(StudySearchOptions, options))
        if capability_id == "studies.get":
            return await self._get(cast(StudyGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: StudySearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "query.term": options.query,
            "pageSize": options.limit,
            "countTotal": "true",
        }
        if options.page_token:
            params["pageToken"] = options.page_token
        result = await self._http.get(
            "https://clinicaltrials.gov/api/v2/studies",
            allowed_hosts=("clinicaltrials.gov",),
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="ClinicalTrials.gov response")
        studies = as_list(payload.get("studies"), context="ClinicalTrials.gov studies")
        next_token = payload.get("nextPageToken")
        total = optional_int(payload.get("totalCount"))
        return AdapterResult(
            data={"studies": studies, "count": len(studies), "total": total},
            source_urls=[result.url],
            page=Page(
                next_cursor=next_token if isinstance(next_token, str) else None,
                total=total,
            ),
            attribution="ClinicalTrials.gov / U.S. National Library of Medicine",
        )

    async def _get(self, options: StudyGetOptions) -> AdapterResult:
        nct_id = options.nct_id.upper()
        result = await self._http.get(
            f"https://clinicaltrials.gov/api/v2/studies/{nct_id}",
            allowed_hosts=("clinicaltrials.gov",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"ClinicalTrials.gov study not found: {nct_id}")
        ensure_success(result, provider=self.provider_id)
        return AdapterResult(
            data={"study": as_object(result.json(), context="ClinicalTrials.gov study")},
            source_urls=[result.url],
            attribution="ClinicalTrials.gov / U.S. National Library of Medicine",
        )


class OpenFDALabelsOptions(BaseModel):
    search: str = Field(min_length=1, max_length=1_000)
    limit: int = Field(default=10, ge=1, le=100)
    skip: int = Field(default=0, ge=0, le=25_000)


class OpenFDARecallsOptions(BaseModel):
    category: Literal["drug", "food", "device"]
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        description="Words in the name of the company that recalls. All of them must fit.",
    )
    product: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        description="Words in the product description. All of them must fit.",
    )
    product_any: list[Annotated[str, Field(min_length=2, max_length=60)]] | None = Field(
        default=None,
        min_length=1,
        max_length=30,
        description="Words or phrases, any of which can be in the product description.",
    )
    food_type: FoodType | None = Field(
        default=None,
        description=(
            "Kind of food, such as bakery for bread, cakes and companies with bakery in the name. "
            "Only for food. FDA has no code for it, so this goes by words."
        ),
    )
    reason: str | None = Field(
        default=None,
        min_length=2,
        max_length=200,
        description="Words in the reason, such as salmonella.",
    )
    state: str | None = Field(
        default=None, pattern=r"^[A-Za-z]{2}$", description="State of the company, such as WI."
    )
    city: str | None = Field(default=None, min_length=2, max_length=100)
    recall_class: Literal["I", "II", "III"] | None = Field(
        default=None, description="I is the most serious."
    )
    reported_from: date | None = Field(
        default=None, description="Only recalls that FDA published on or after this date."
    )
    reported_to: date | None = None
    search: str | None = Field(
        default=None,
        max_length=1_000,
        description="A condition in openFDA's own query language, added to the other options.",
    )
    order: Literal["newest", "relevance"] = Field(
        default="newest",
        description=(
            "newest puts the recall that FDA published last on top. relevance follows openFDA's "
            "own ranking for words in search, and mixes old and new."
        ),
    )
    limit: int = Field(default=10, ge=1, le=100)
    skip: int = Field(default=0, ge=0, le=25_000)

    @field_validator("company", "product", "reason", "city")
    @classmethod
    def has_a_word(cls, value: str | None) -> str | None:
        # Without a word the filter would vanish and every recall would come back.
        if value is not None and not re.search(r"[^\W_]", value):
            raise ValueError("give at least one word or number")
        return value

    @field_validator("product_any")
    @classmethod
    def each_has_a_word(cls, value: list[str] | None) -> list[str] | None:
        return value if value is None else [str(cls.has_a_word(one)) for one in value]

    @model_validator(mode="after")
    def food_type_is_for_food(self) -> Self:
        if self.food_type and self.category != "food":
            raise ValueError("food_type needs category food")
        return self

    @property
    def condition(self) -> str | None:
        parts = []
        for field, text in (
            ("recalling_firm", self.company),
            ("product_description", self.product),
            ("reason_for_recall", self.reason),
            ("city", self.city),
        ):
            # The words stand apart, so Tyson Foods also finds Tyson Fresh Foods.
            words = re.findall(r"[^\W_]+", text or "")
            parts += [f'{field}:"{word}"' for word in words]
        if self.product_any:
            phrases = [" ".join(re.findall(r"[^\W_]+", one)) for one in self.product_any]
            anyone = '" OR "'.join(phrases)
            parts.append(f'product_description:("{anyone}")')
        if self.food_type:
            parts.append(food_condition(self.food_type))
        if self.state:
            parts.append(f'state:"{self.state.upper()}"')
        if self.recall_class:
            parts.append(f'classification.exact:"Class {self.recall_class}"')
        if self.reported_from or self.reported_to:
            first = self.reported_from or date(2004, 1, 1)
            last = self.reported_to or date.today()
            parts.append(f"report_date:[{first:%Y%m%d} TO {last:%Y%m%d}]")
        if self.search:
            parts.append(f"({self.search})" if parts else self.search)
        return " AND ".join(parts) or None


class OpenFDAEndpointOptions(BaseModel):
    search: str = Field(min_length=1, max_length=1_000)
    limit: int = Field(default=10, ge=1, le=100)
    skip: int = Field(default=0, ge=0, le=25_000)


def _no_matches(result: HttpResult) -> bool:
    """openFDA answers a search without a match with HTTP 404 and this body."""
    try:
        error = as_object(as_object(result.json()).get("error"))
    except UpstreamError:
        return False
    return error.get("code") == "NOT_FOUND" and "No matches" in str(error.get("message"))


class OpenFDAAdapter(SourceAdapter):
    provider_id = "openfda"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="openFDA",
            description=(
                "Search FDA drug labels, drug NDC listings, device 510(k) clearances, "
                "and food, drug, and device enforcement reports."
            ),
            homepage="https://open.fda.gov",
            license="U.S. Government public data; openFDA terms apply",
            attribution="U.S. Food and Drug Administration / openFDA",
            capabilities=(
                CapabilityDescriptor(
                    id="drug.labels.search",
                    summary="Search openFDA structured product labeling records.",
                    input_model=OpenFDALabelsOptions,
                ),
                CapabilityDescriptor(
                    id="recalls.search",
                    summary=(
                        "Which food, drug or device companies in this state had a recall? Search "
                        "FDA recalls by company, kind of food such as bakery, product, reason, "
                        "state, class and date."
                    ),
                    input_model=OpenFDARecallsOptions,
                ),
                CapabilityDescriptor(
                    id="drug.ndc.search",
                    summary="Search the FDA drug NDC directory.",
                    input_model=OpenFDAEndpointOptions,
                ),
                CapabilityDescriptor(
                    id="device.510k.search",
                    summary="Search FDA device 510(k) premarket notifications.",
                    input_model=OpenFDAEndpointOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "drug.labels.search":
            labels = cast(OpenFDALabelsOptions, options)
            return await self._query(
                "https://api.fda.gov/drug/label.json",
                search=labels.search,
                limit=labels.limit,
                skip=labels.skip,
            )
        if capability_id == "recalls.search":
            recalls = cast(OpenFDARecallsOptions, options)
            result = await self._query(
                f"https://api.fda.gov/{recalls.category}/enforcement.json",
                search=recalls.condition,
                limit=recalls.limit,
                skip=recalls.skip,
                sort="report_date:desc" if recalls.order == "newest" else None,
            )
            data = as_object(result.data)
            note = (
                "One recall can have many rows, one for each product. A recalling firm is matched "
                "by name, and the rows do not say if it makes, sells or serves the product."
            )
            if recalls.category == "food":
                note += (
                    " Recalls of meat, poultry and egg products are run by USDA and are not here."
                )
            rows = as_list(data["results"])
            if recalls.food_type:
                for row in rows:
                    if isinstance(row, dict):
                        row["food_type_match"] = food_match(recalls.food_type, row)
                note += (
                    " FDA has no code for the kind of food, so food_type goes by words. "
                    "food_type_match says whether the company's name or only the product does. "
                    "A match on the product alone can be an importer, a shop or a kitchen."
                )
            data["companies"] = recalling_companies(rows)
            data["note"] = f"{note} companies sums up the rows shown here."
            return result
        if capability_id == "drug.ndc.search":
            ndc = cast(OpenFDAEndpointOptions, options)
            return await self._query(
                "https://api.fda.gov/drug/ndc.json",
                search=ndc.search,
                limit=ndc.limit,
                skip=ndc.skip,
            )
        if capability_id == "device.510k.search":
            device = cast(OpenFDAEndpointOptions, options)
            return await self._query(
                "https://api.fda.gov/device/510k.json",
                search=device.search,
                limit=device.limit,
                skip=device.skip,
            )
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _query(
        self,
        url: str,
        *,
        search: str | None,
        limit: int,
        skip: int,
        sort: str | None = None,
    ) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "limit": limit,
            "skip": skip,
        }
        if search:
            params["search"] = search
        if sort:
            params["sort"] = sort
        if self._settings.openfda_api_key:
            params["api_key"] = self._settings.openfda_api_key
        result = await self._http.get(url, allowed_hosts=("api.fda.gov",), params=params)
        if result.status_code == 404 and _no_matches(result):
            return AdapterResult(
                data={"results": [], "count": 0, "total": 0},
                source_urls=[result.source_url("api_key")],
                page=Page(next_cursor=None, total=0),
                attribution="U.S. Food and Drug Administration / openFDA",
            )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="openFDA response")
        results = as_list(payload.get("results"), context="openFDA results")
        meta = as_object(payload.get("meta"), context="openFDA metadata")
        meta_results = as_object(meta.get("results"), context="openFDA result metadata")
        total = optional_int(meta_results.get("total"))
        return AdapterResult(
            data={
                "results": results,
                "count": len(results),
                "total": total,
                "last_updated": meta.get("last_updated"),
            },
            source_urls=[result.source_url("api_key")],
            page=Page(
                next_cursor=(
                    str(skip + limit) if total is not None and skip + len(results) < total else None
                ),
                total=total,
            ),
            attribution="U.S. Food and Drug Administration / openFDA",
        )


class FederalRegisterSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=100)
    order: Literal["relevance", "newest", "oldest"] = "relevance"
    published_after: date | None = None
    published_before: date | None = None


class FederalRegisterDocumentOptions(BaseModel):
    document_number: str = Field(min_length=3, max_length=80)


class FederalRegisterAdapter(SourceAdapter):
    provider_id = "federalregister"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Federal Register",
            description="Search U.S. Federal Register documents and retrieve document records.",
            homepage="https://www.federalregister.gov",
            license="U.S. Government public data; Federal Register terms apply",
            attribution="Office of the Federal Register / NARA",
            capabilities=(
                CapabilityDescriptor(
                    id="documents.search",
                    summary="Search Federal Register documents.",
                    input_model=FederalRegisterSearchOptions,
                ),
                CapabilityDescriptor(
                    id="documents.get",
                    summary="Get one Federal Register document by document number.",
                    input_model=FederalRegisterDocumentOptions,
                ),
                CapabilityDescriptor(
                    id="agencies.list",
                    summary="List Federal Register agencies.",
                    input_model=EmptyOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "documents.search":
            return await self._search(cast(FederalRegisterSearchOptions, options))
        if capability_id == "documents.get":
            return await self._get(cast(FederalRegisterDocumentOptions, options))
        if capability_id == "agencies.list":
            return await self._agencies()
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: FederalRegisterSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "conditions[term]": options.query,
            "per_page": options.limit,
            "page": options.page,
            "order": options.order,
        }
        if options.published_after:
            params["conditions[publication_date][gte]"] = options.published_after.isoformat()
        if options.published_before:
            params["conditions[publication_date][lte]"] = options.published_before.isoformat()
        result = await self._http.get(
            "https://www.federalregister.gov/api/v1/documents.json",
            allowed_hosts=("www.federalregister.gov",),
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Federal Register response")
        results = as_list(payload.get("results"), context="Federal Register documents")
        total = optional_int(payload.get("count"))
        next_page = payload.get("next_page_url")
        return AdapterResult(
            data={"documents": results, "count": len(results), "total": total},
            source_urls=[result.url],
            page=Page(
                next_cursor=str(options.page + 1) if isinstance(next_page, str) else None,
                total=total,
            ),
            attribution="Office of the Federal Register / NARA",
        )

    async def _get(self, options: FederalRegisterDocumentOptions) -> AdapterResult:
        result = await self._http.get(
            "https://www.federalregister.gov/api/v1/documents/"
            f"{quote(options.document_number, safe='')}.json",
            allowed_hosts=("www.federalregister.gov",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(
                f"Federal Register document not found: {options.document_number}"
            )
        ensure_success(result, provider=self.provider_id)
        return AdapterResult(
            data={"document": as_object(result.json(), context="Federal Register document")},
            source_urls=[result.url],
            attribution="Office of the Federal Register / NARA",
        )

    async def _agencies(self) -> AdapterResult:
        result = await self._http.get(
            "https://www.federalregister.gov/api/v1/agencies.json",
            allowed_hosts=("www.federalregister.gov",),
            params={"per_page": 1000},
        )
        ensure_success(result, provider=self.provider_id)
        agencies = as_list(result.json(), context="Federal Register agencies")
        return AdapterResult(
            data={"agencies": agencies, "count": len(agencies)},
            source_urls=[result.url],
            attribution="Office of the Federal Register / NARA",
        )


class RecipientLocation(BaseModel):
    """One USAspending recipient_locations filter entry."""

    country: str = Field(default="USA", pattern=r"^[A-Z]{2,3}$")
    state: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    city: str | None = Field(default=None, min_length=1, max_length=100)


class USAspendingSearchOptions(BaseModel):
    query: str | None = Field(default=None, min_length=1, max_length=500)
    # USAspending matches each entry as a phrase and wants its marks exactly as filed.
    recipient_search_text: list[str] | None = Field(
        default=None,
        min_length=1,
        max_length=10,
        description=(
            "Company names, any of which fits. Other spellings are searched too, such as J.B. for "
            "JB, & for and, Bros for Brothers and Co for Company."
        ),
    )
    agency: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Federal department or agency that signed the award, by name or short name, such as "
            "Department of Defense, DoD, Navy or DLA."
        ),
    )
    locations: list[RecipientLocation] | None = Field(
        default=None, min_length=1, max_length=5, description="Where the recipient is."
    )
    performed_in: list[RecipientLocation] | None = Field(
        default=None,
        min_length=1,
        max_length=5,
        description='Where the work is done, such as [{"state": "TX"}].',
    )
    naics_codes: list[Annotated[str, Field(pattern=r"^\d{2}(\d{2}|\d{4})?$")]] | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description=(
            "Industry codes of the work with 2, 4 or 6 digits, such as 561720 for janitorial "
            "services. A contract with any of them fits."
        ),
    )
    psc_codes: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9]{4}$")]] | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description="Product or service codes with 4 characters, such as S201.",
    )
    assistance_listings: list[Annotated[str, Field(pattern=r"^\d{2}\.\w{3}$")]] | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description=(
            "Numbers of grant programs, such as 93.224 for health centers. Set award_type_codes to "
            '["02", "03", "04", "05"] with it.'
        ),
    )
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=1_000)
    start_date: date | None = Field(
        default=None,
        description="Awards with any payment or change on or after this date, old ones included.",
    )
    end_date: date | None = Field(
        default=None, description="Awards with any payment or change on or before this date."
    )
    new_awards_only: bool = Field(
        default=False,
        description=(
            "Only awards first made between start_date and end_date. start_date is 90 days ago "
            "when left out."
        ),
    )
    ends_from: date | None = Field(
        default=None,
        description=(
            "Only awards whose end date is on or after this date, soonest first. Use it with "
            "ends_to for contracts that run out soon. It is today when only ends_to is set."
        ),
    )
    ends_to: date | None = Field(
        default=None, description="Only awards whose end date is on or before this date."
    )
    include_total: bool = Field(
        default=False, description="Count every matching award with one more request."
    )
    award_type_codes: list[str] = Field(
        default_factory=lambda: ["A", "B", "C", "D"],
        min_length=1,
        max_length=30,
        description="A to D are contracts, 02 to 05 are grants and 07 to 08 are loans.",
    )
    sort: Literal["Award Amount", "Award ID", "Start Date", "End Date"] = "Award Amount"
    order: Literal["asc", "desc"] = "desc"

    @field_validator("recipient_search_text")
    @classmethod
    def _usable_recipient_text(cls, values: list[str] | None) -> list[str] | None:
        if values is None:
            return None
        cleaned = [value.strip() for value in values]
        if any(not value or len(value) > 100 for value in cleaned):
            raise ValueError("Each recipient search text must be 1 to 100 characters")
        return cleaned

    @model_validator(mode="after")
    def _one_search_criterion(self) -> Self:
        if not (
            self.query
            or self.recipient_search_text
            or self.naics_codes
            or self.psc_codes
            or self.assistance_listings
            or self.locations
            or self.performed_in
            or self.agency
        ):
            raise ValueError(
                "Provide a keyword query, recipient_search_text, naics_codes, psc_codes, "
                "assistance_listings, an agency or a place"
            )
        if self.ends_to and self.ends_to < (self.ends_from or date.today()):
            raise ValueError("ends_to is before ends_from, which is today when left out")
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValueError("start_date is after end_date")
        return self

    @property
    def by_end(self) -> bool:
        return bool(self.ends_from or self.ends_to)


class USAspendingAwardOptions(BaseModel):
    award_id: str = Field(min_length=3, max_length=200)


_ACTIVE_DAYS = 5 * 365
_MAX_END_PAGES = 30
_AWARD_FIELDS = (
    "Award ID",
    "Recipient Name",
    "Recipient UEI",
    "Award Amount",
    "Description",
    "Awarding Agency",
    "Awarding Sub Agency",
    "Start Date",
    "End Date",
    "Base Obligation Date",
    "NAICS",
    "PSC",
    "Assistance Listings",
    "Primary Place of Performance",
    "Recipient Location",
    # Needed before an award detail can be followed by its own id.
    "generated_internal_id",
)


def _award_row(raw: JsonValue) -> JsonValue:
    """Give the places as one line, and link to the public page of the award."""
    row = dict(as_object(raw, context="USAspending award"))
    for name in ("Primary Place of Performance", "Recipient Location"):
        place = row.get(name)
        if isinstance(place, dict):
            parts = [place.get(key) for key in ("address_line1", "address_line2", "city_name")]
            region = " ".join(str(place[key]) for key in ("state_code", "zip5") if place.get(key))
            country = place.get("country_name")
            parts += [region, None if country == "UNITED STATES" else country]
            row[name] = ", ".join(str(part) for part in parts if part) or None
    # The name of the grant program. A program that was renamed is listed once, by its last name.
    programs = row.pop("Assistance Listings", None)
    if isinstance(programs, list) and programs:
        listed = [as_object(one) for one in programs]
        named = {str(one.get("cfda_number")): one.get("cfda_program_title") for one in listed}
        row["Assistance Listings"] = [{"number": k, "program": v} for k, v in named.items()]
    if award := row.get("generated_internal_id"):
        row["award_url"] = f"https://www.usaspending.gov/award/{award}"
    return row


_LISTED_OTHERWISE = "found_by_parent_or_other_name"


def _recipient_names(asked: list[str]) -> list[str]:
    """Every usual spelling of a name. One word alone is left as it is."""
    most = max(1, 10 // len(asked))  # Sixteen names in one search answer with an error.
    names = [
        name
        for text in asked
        for name in (spellings(text, most=most) if len(text.split()) > 1 else [text])
    ]
    return list(dict.fromkeys(names))


def _with_match(row: JsonValue, asked: list[WantedName]) -> JsonValue:
    """Say how near the name on the award is to the name asked."""
    award = as_object(row, context="USAspending award")
    name = str(award.get("Recipient Name") or "")
    ranks = [match for one in asked if (match := one.match(name))]
    return {**award, "name_match": min(ranks, key=MATCHES.index) if ranks else _LISTED_OTHERWISE}


class USAspendingAdapter(SourceAdapter):
    provider_id = "usaspending"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="USAspending",
            description="Search U.S. federal prime awards and retrieve award records.",
            homepage="https://www.usaspending.gov",
            license="U.S. Government public data; USAspending terms apply",
            attribution="USAspending.gov / U.S. Department of the Treasury",
            capabilities=(
                CapabilityDescriptor(
                    id="awards.search",
                    summary=(
                        "Which companies won new federal contracts in this industry and state, and "
                        "which contracts run out soon? Search awards by keyword, recipient, NAICS "
                        "code, place, award date and end date."
                    ),
                    input_model=USAspendingSearchOptions,
                ),
                CapabilityDescriptor(
                    id="awards.get",
                    summary="Get one federal award by generated award id.",
                    input_model=USAspendingAwardOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "awards.search":
            return await self._search(cast(USAspendingSearchOptions, options))
        if capability_id == "awards.get":
            return await self._get(cast(USAspendingAwardOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    @staticmethod
    def _filters(options: USAspendingSearchOptions) -> dict[str, JsonValue]:
        filters: dict[str, JsonValue] = {"award_type_codes": list(options.award_type_codes)}
        if options.query:
            filters["keywords"] = [options.query]
        if options.recipient_search_text:
            filters["recipient_search_text"] = [*_recipient_names(options.recipient_search_text)]
        for name, places in (
            ("recipient_locations", options.locations),
            ("place_of_performance_locations", options.performed_in),
        ):
            if places:
                filters[name] = [
                    place.model_dump(mode="json", exclude_none=True) for place in places
                ]
        if options.naics_codes:
            filters["naics_codes"] = {"require": list(options.naics_codes)}
        if options.psc_codes:
            filters["psc_codes"] = [code.upper() for code in options.psc_codes]
        if options.assistance_listings:
            filters["program_numbers"] = list(options.assistance_listings)
        first, last = options.start_date, options.end_date
        today = date.today()
        if options.new_awards_only:
            first = first or (last or today) - timedelta(days=90)
        elif options.by_end:
            # Every award that runs now had a payment or a change since then, with few exceptions.
            first = first or today - timedelta(days=_ACTIVE_DAYS)
        if first or last:
            period: dict[str, JsonValue] = {
                "start_date": (first or date(2007, 10, 1)).isoformat(),
                "end_date": (last or today).isoformat(),
            }
            if options.new_awards_only:
                period["date_type"] = "new_awards_only"
            filters["time_period"] = [period]
        return filters

    async def _page(
        self, filters: dict[str, JsonValue], *, page: int, limit: int, sort: str, order: str
    ) -> tuple[HttpResult, list[JsonValue], bool]:
        body: dict[str, JsonValue] = {
            "filters": filters,
            "fields": list(_AWARD_FIELDS),
            "page": page,
            "limit": limit,
            "sort": sort,
            "order": order,
        }
        result = await self._http.post_json(
            "https://api.usaspending.gov/api/v2/search/spending_by_award/",
            allowed_hosts=("api.usaspending.gov",),
            json_body=body,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="USAspending response")
        rows = as_list(payload.get("results"), context="USAspending awards")
        metadata = as_object(payload.get("page_metadata"), context="USAspending page")
        return result, rows, metadata.get("hasNext") is True

    async def _read(self, path: str, body: dict[str, JsonValue] | None = None) -> JsonValue:
        url = f"https://api.usaspending.gov/api/v2/{path}"
        hosts = ("api.usaspending.gov",)
        if body is None:
            result = await self._http.get(url, allowed_hosts=hosts)
        else:
            result = await self._http.post_json(url, allowed_hosts=hosts, json_body=body)
        ensure_success(result, provider=self.provider_id)
        return result.json()

    async def _count(self, filters: dict[str, JsonValue]) -> int:
        """The publisher counts by kind of award. Kinds that were not asked are zero."""
        result = await self._http.post_json(
            "https://api.usaspending.gov/api/v2/search/spending_by_award_count/",
            allowed_hosts=("api.usaspending.gov",),
            json_body={"filters": filters},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="USAspending count")
        counts = as_object(payload.get("results"), context="USAspending counts")
        numbers = [optional_int(value) for value in counts.values()]
        if not numbers or None in numbers:
            raise UpstreamError("USAspending sent no readable count of the awards")
        return sum(number for number in numbers if number is not None)

    async def _search(self, options: USAspendingSearchOptions) -> AdapterResult:
        filters = self._filters(options)
        if options.agency:
            agency = await find_agency(self._read, options.agency, "awarding")
            filters["agencies"] = [*agency.filters]
        if options.by_end:
            return await self._ending(options, filters)
        asked = options.recipient_search_text or []
        result, results, more = await self._page(
            filters, page=options.page, limit=options.limit, sort=options.sort, order=options.order
        )
        shorter = [bare_name(name) for name in asked]
        if (
            asked
            and not results
            and shorter != [" ".join(name.upper().split()) for name in asked]
            and (options.page == 1 or not await self._count(filters))
        ):
            # The company can be filed with another legal ending, or with none.
            filters["recipient_search_text"] = [*_recipient_names(shorter)]
            result, results, more = await self._page(
                filters,
                page=options.page,
                limit=options.limit,
                sort=options.sort,
                order=options.order,
            )
        total = await self._count(filters) if options.include_total else None
        data: dict[str, JsonValue] = {
            "awards": [_award_row(row) for row in results],
            "count": len(results),
            "total": total,
        }
        if asked:
            wanted = [WantedName(name) for name in asked]
            data["awards"] = [_with_match(_award_row(row), wanted) for row in results]
            data["names_searched"] = filters["recipient_search_text"]
            data["name_note"] = CANDIDATE_NOTE
        if options.new_awards_only:
            data["note"] = (
                "These awards were first made in the dates asked. The Department of Defense "
                "publishes its awards 90 days late, so its newest ones are missing."
            )
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=Page(next_cursor=str(options.page + 1) if more else None, total=total),
            attribution="USAspending.gov / U.S. Department of the Treasury",
        )

    async def _ending(
        self, options: USAspendingSearchOptions, filters: dict[str, JsonValue]
    ) -> AdapterResult:
        """The publisher cannot filter by end date, so read from the last end date backwards."""
        first = (options.ends_from or date.today()).isoformat()
        last = options.ends_to.isoformat() if options.ends_to else "9999-12-31"
        fits: list[JsonValue] = []
        undated = read = 0
        page, more, url = 1, True, ""
        while more:
            if page > _MAX_END_PAGES:
                raise InvalidOptions(
                    f"More than {read:,} of these awards end after {first}, which is too many to "
                    "read. Add a NAICS code, a place or a later start_date"
                )
            result, rows, more = await self._page(
                filters, page=page, limit=100, sort="End Date", order="desc"
            )
            url = result.url
            read += len(rows)
            days = [str(as_object(row).get("End Date") or "") for row in rows]
            undated += days.count("")
            fits += [row for row, day in zip(rows, days, strict=True) if first <= day <= last]
            if any(day and day < first for day in days):
                break
            page += 1
        fits.sort(key=lambda row: str(as_object(row).get("End Date")))
        start = (options.page - 1) * options.limit
        shown = [_award_row(row) for row in fits[start : start + options.limit]]
        until = f" to {options.ends_to}" if options.ends_to else ""
        note = (
            f"Awards that end from {first}{until}, soonest first. The end date is the one on file "
            "today. An agency can add an option year, or replace the contract early."
        )
        if undated:
            note += f" {undated} awards without an end date are left out."
        if {"02", "03", "04", "05"} & set(options.award_type_codes):
            note += (
                " For grants this date can lag months behind an extension, so a grant that runs "
                "today can be missing. For health center and other HRSA grants use "
                "hrsa-health-centers grants.search."
            )
        if not options.start_date:
            note += (
                " An award without a payment or a change in the last five years is missing. Set "
                "start_date for older ones."
            )
        return AdapterResult(
            data={"awards": shown, "count": len(shown), "total": len(fits), "note": note},
            source_urls=[url],
            page=Page(
                next_cursor=str(options.page + 1) if start + options.limit < len(fits) else None,
                total=len(fits),
            ),
            attribution="USAspending.gov / U.S. Department of the Treasury",
        )

    async def _get(self, options: USAspendingAwardOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.usaspending.gov/api/v2/awards/{quote(options.award_id, safe='')}/",
            allowed_hosts=("api.usaspending.gov",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"USAspending award not found: {options.award_id}")
        ensure_success(result, provider=self.provider_id)
        return AdapterResult(
            data={"award": as_object(result.json(), context="USAspending award")},
            source_urls=[result.url],
            attribution="USAspending.gov / U.S. Department of the Treasury",
        )


class NPISearchOptions(BaseModel):
    first_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    organization_name: str | None = Field(default=None, max_length=200)
    taxonomy_description: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, max_length=100)
    state: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")
    postal_code: str | None = Field(default=None, pattern=r"^\d{5}(?:-\d{4})?$")
    limit: int = Field(default=20, ge=1, le=200)
    skip: int = Field(default=0, ge=0, le=1_000)

    @model_validator(mode="after")
    def require_search_term(self) -> Self:
        if not any(
            (
                self.first_name,
                self.last_name,
                self.organization_name,
                self.taxonomy_description,
                self.city,
                self.state,
                self.postal_code,
            )
        ):
            raise ValueError("at least one search term is required")
        return self


class NPIGetOptions(BaseModel):
    number: str = Field(pattern=r"^\d{10}$")


class NPIAdapter(SourceAdapter):
    provider_id = "npi"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NPI Registry",
            description="Search U.S. healthcare provider identities, taxonomies, and locations.",
            homepage="https://npiregistry.cms.hhs.gov",
            license="U.S. Government public data; NPPES terms apply",
            attribution="Centers for Medicare & Medicaid Services",
            capabilities=(
                CapabilityDescriptor(
                    id="providers.search",
                    summary="Search NPI provider records by name, organization, or location.",
                    input_model=NPISearchOptions,
                ),
                CapabilityDescriptor(
                    id="providers.get",
                    summary="Get one NPI provider record by 10-digit NPI.",
                    input_model=NPIGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "providers.search":
            return await self._search(cast(NPISearchOptions, options))
        if capability_id == "providers.get":
            return await self._get(cast(NPIGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _query(self, params: dict[str, str | int | float | bool | None]) -> AdapterResult:
        result = await self._http.get(
            "https://npiregistry.cms.hhs.gov/api/",
            allowed_hosts=("npiregistry.cms.hhs.gov",),
            params={"version": "2.1", **params},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="NPI response")
        results = as_list(payload.get("results"), context="NPI results")
        total = optional_int(payload.get("result_count"))
        return AdapterResult(
            data={
                "results": results,
                "count": len(results),
                "total": total,
                "results_truncated": payload.get("results_truncated"),
            },
            source_urls=[result.url],
            page=Page(next_cursor=None, total=total),
            attribution="Centers for Medicare & Medicaid Services",
        )

    async def _search(self, options: NPISearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "limit": options.limit,
            "skip": options.skip,
        }
        fields = {
            "first_name": options.first_name,
            "last_name": options.last_name,
            "organization_name": options.organization_name,
            "taxonomy_description": options.taxonomy_description,
            "city": options.city,
            "state": options.state.upper() if options.state else None,
            "postal_code": options.postal_code,
        }
        for key, value in fields.items():
            if value:
                params[key] = value
        result = await self._query(params)
        records = result.data.get("results") if isinstance(result.data, dict) else None
        count = len(records) if isinstance(records, list) else 0
        if result.page is not None and result.page.total is not None:
            if options.skip + count < result.page.total:
                result.page.next_cursor = str(options.skip + options.limit)
        return result

    async def _get(self, options: NPIGetOptions) -> AdapterResult:
        result = await self._query({"number": options.number})
        results = result.data.get("results") if isinstance(result.data, dict) else None
        if not isinstance(results, list) or not results:
            raise ResourceNotFound(f"NPI record not found: {options.number}")
        result.data = {"provider": results[0]}
        return result


class SECCompanyOptions(BaseModel):
    identifier: str = Field(min_length=1, max_length=80)


class SECRevenueOptions(BaseModel):
    identifier: str = Field(
        min_length=1, max_length=80, description="Ticker (e.g. TGT) or numeric CIK."
    )
    years: int = Field(default=3, ge=1, le=10)


class SECFilingsSearchOptions(BaseModel):
    identifier: str = Field(
        min_length=1,
        max_length=80,
        description="Ticker (e.g. AAPL) or numeric CIK (e.g. 0000320193).",
    )
    form: str | None = Field(
        default=None,
        max_length=40,
        description="Exact SEC form type, e.g. 10-K. Omit to include every form.",
    )
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=10_000)

    @field_validator("form")
    @classmethod
    def _normalize_form(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = " ".join(value.split()).upper()
        return normalized or None


SEC_REVENUE_LABELS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
    "SalesRevenueNet",
)


def annual_revenue(
    facts: list[tuple[str, dict[str, JsonValue]]],
) -> list[dict[str, JsonValue]]:
    """One full-year figure per period end, newest first. Quarters are never shown as years."""
    best: dict[str, tuple[str, dict[str, JsonValue]]] = {}
    for label, fact in facts:
        start, end, value = fact.get("start"), fact.get("end"), fact.get("value")
        if not (isinstance(start, str) and isinstance(end, str)):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        # Fiscal years run 52 or 53 weeks.
        if not 350 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 380:
            continue
        held = best.get(end)
        if held is not None:
            held_value = held[1]["value"]
            same = held[0] == label
            # A later filing restates the same label. Across labels, the total is larger.
            newer = str(fact.get("filed") or "") > str(held[1].get("filed") or "")
            larger = isinstance(held_value, (int, float)) and value > held_value
            if not (newer if same else larger):
                continue
        best[end] = (label, fact)
    return [
        {
            "revenue": fact["value"],
            "period_start": fact["start"],
            "period_end": end,
            "label": label,
            "form": fact.get("form"),
            "filed": fact.get("filed"),
            "filing_url": fact.get("filing_index_url"),
        }
        for end, (label, fact) in sorted(best.items(), reverse=True)
    ]


class SECAdapter(SourceAdapter):
    provider_id = "sec"
    discovery_hosts = ("data.sec.gov",)

    def check_configuration(self) -> None:
        require_contact(self._settings, "SEC EDGAR")

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SEC EDGAR",
            description=(
                "Resolve a ticker or CIK, retrieve SEC company submissions, and list "
                "recent filings with their primary documents."
            ),
            homepage="https://www.sec.gov/edgar",
            license="U.S. Government public records; SEC fair-access terms apply",
            attribution="U.S. Securities and Exchange Commission",
            capabilities=(
                CapabilityDescriptor(
                    id="companies.get",
                    summary="Get SEC company submissions by ticker or CIK.",
                    input_model=SECCompanyOptions,
                ),
                CapabilityDescriptor(
                    id="companies.revenue",
                    summary=(
                        "Get a public company's annual revenue for its latest fiscal years by "
                        "ticker or CIK, with the filing behind each year."
                    ),
                    input_model=SECRevenueOptions,
                ),
                CapabilityDescriptor(
                    id="companies.by_revenue",
                    summary=(
                        "List public companies by annual revenue, such as those with sales over "
                        "$2 billion, with the fiscal period and filing of each."
                    ),
                    input_model=SECRevenueScreenOptions,
                ),
                CapabilityDescriptor(
                    id="filings.search",
                    summary=(
                        "List recent SEC filings and filed forms by ticker or CIK with the primary "
                        "document URL; newest first, offset paging over the recent "
                        "submissions block only."
                    ),
                    input_model=SECFilingsSearchOptions,
                ),
                CapabilityDescriptor(
                    id="companies.search",
                    summary=(
                        "Find SEC registrants and their CIKs by company name or ticker "
                        "from the SEC company tickers file; one Organization per CIK."
                    ),
                    input_model=SECCompanySearchOptions,
                ),
                CapabilityDescriptor(
                    id="financials.concept",
                    summary=(
                        "List every XBRL fact a company reported for one concept, taxonomy "
                        "and unit (e.g. us-gaap AccountsPayableCurrent in USD), newest "
                        "period first, optionally for one form, with offset paging. One "
                        "Observation per fact, linked to its filing."
                    ),
                    input_model=SECConceptOptions,
                ),
                CapabilityDescriptor(
                    id="filings.history",
                    summary=(
                        "List historical filings from an archived "
                        "submissions file named by the same company's current feed; "
                        "returns the other files so paging can continue."
                    ),
                    input_model=SECFilingsHistoryOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {
            "companies.search",
            "companies.revenue",
            "companies.by_revenue",
            "financials.concept",
            "filings.history",
        }

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id not in (
            "companies.get",
            "companies.revenue",
            "companies.by_revenue",
            "filings.search",
            "companies.search",
            "financials.concept",
            "filings.history",
        ):
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        self.check_configuration()
        if capability_id == "companies.search":
            return await self._company_search(cast(SECCompanySearchOptions, options))
        if capability_id == "companies.revenue":
            return await self._revenue(cast(SECRevenueOptions, options))
        if capability_id == "companies.by_revenue":
            return await self._by_revenue(cast(SECRevenueScreenOptions, options))
        if capability_id == "financials.concept":
            return await self._concept(cast(SECConceptOptions, options))
        if capability_id == "filings.history":
            return await self._history(cast(SECFilingsHistoryOptions, options))
        if capability_id == "filings.search":
            return await self._filings(cast(SECFilingsSearchOptions, options))
        company = cast(SECCompanyOptions, options)
        _, payload, source_urls = await self._submissions(company.identifier)
        return AdapterResult(
            data={"company": payload},
            source_urls=source_urls,
            attribution="U.S. Securities and Exchange Commission",
        )

    async def _filings(self, options: SECFilingsSearchOptions) -> AdapterResult:
        cik, payload, source_urls = await self._submissions(options.identifier)
        rows, skipped = recent_filing_rows(payload, cik=cik)
        recent_count = len(rows)
        rows, note = self._select_form(rows, options.form, skipped=skipped)
        total = len(rows)
        window = rows[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        raw_tickers = payload.get("tickers")
        tickers = raw_tickers if isinstance(raw_tickers, list) else []
        raw_exchanges = payload.get("exchanges")
        exchanges = raw_exchanges if isinstance(raw_exchanges, list) else []
        company: dict[str, JsonValue] = {
            "cik": payload.get("cik") or cik,
            "name": payload.get("name"),
            "tickers": tickers,
            "exchanges": exchanges,
        }
        filings: JsonValue = cast(JsonValue, window)
        data: dict[str, JsonValue] = {
            "company": company,
            "filings": filings,
            "count": len(window),
            "total": total,
            "form": options.form,
            "offset": options.offset,
            "limit": options.limit,
            "scope": "recent_submissions",
            "recent_filing_count": recent_count,
            "older_filings_available": older_filings_available(payload),
            "older_filing_count": older_filing_count(payload),
            **note,
        }
        return AdapterResult(
            data=data,
            source_urls=source_urls,
            page=Page(next_cursor=str(end) if end < total else None, total=total),
            attribution="U.S. Securities and Exchange Commission",
        )

    async def _company_search(self, options: SECCompanySearchOptions) -> AdapterResult:
        tickers = await self._http.get(SEC_TICKERS_URL, allowed_hosts=("www.sec.gov",))
        ensure_success(tickers, provider=self.provider_id)
        companies, skipped = company_list(as_object(tickers.json(), context="SEC ticker map"))
        matches = search_companies(companies, options.query)
        window = matches[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        data: dict[str, JsonValue] = {
            "query": options.query,
            "companies": cast(JsonValue, window),
            "count": len(window),
            "total": len(matches),
            "offset": options.offset,
            "limit": options.limit,
            "scope": "company_tickers_file",
        }
        if skipped:
            data["note"] = f"{skipped} entries in the SEC company list could not be read."
        return AdapterResult(
            data=data,
            source_urls=[tickers.url],
            page=Page(next_cursor=str(end) if end < len(matches) else None, total=len(matches)),
            primitives=[organization_primitive(self.provider_id, row) for row in window],
            attribution="U.S. Securities and Exchange Commission",
        )

    async def _revenue(self, options: SECRevenueOptions) -> AdapterResult:
        """Companies change the label they report revenue under, so one label can be years old."""
        cik, company, urls = await self._submissions(options.identifier)
        cik = cik.zfill(10)
        results = await asyncio.gather(
            *(
                self._http.get(
                    f"{SEC_CONCEPT_ROOT}/CIK{cik}/us-gaap/{label}.json",
                    allowed_hosts=("data.sec.gov",),
                )
                for label in SEC_REVENUE_LABELS
            )
        )
        facts: list[tuple[str, dict[str, JsonValue]]] = []
        unusable = 0
        for label, result in zip(SEC_REVENUE_LABELS, results, strict=True):
            if result.status_code == 404:
                continue
            ensure_success(result, provider=self.provider_id)
            urls.append(result.url)
            units = as_object(as_object(result.json(), context="SEC concept").get("units"))
            if "USD" not in units:
                continue
            concept = parse_concept(
                as_object(result.json()), cik=cik, taxonomy="us-gaap", concept=label, unit="USD"
            )
            unusable += concept.unusable_fact_count
            facts += [(label, fact) for fact in concept.facts]
        # Revenue covers a period, so facts that all lack a start date are unreadable.
        if facts and not any(fact.get("start") for _, fact in facts):
            raise UpstreamError(
                "SEC revenue facts have no start dates. The answer could not be read, so it is "
                "not evidence that no revenue was reported"
            )
        years = annual_revenue(facts)[: options.years]
        if not years:
            raise ResourceNotFound(
                f"No annual revenue in US dollars for {options.identifier} under the usual "
                "labels. Read its latest 10-K, 20-F or 40-F with filings.search"
            )
        name = str(company.get("name") or options.identifier)
        return AdapterResult(
            data={
                "company": {"cik": cik, "name": name},
                "currency": "USD",
                "annual_revenue": cast(JsonValue, years),
                "latest_period_end": years[0]["period_end"],
                "note": (
                    "Fiscal years as filed, newest first. Check latest_period_end. If two labels "
                    "report the same year, the larger total is shown."
                )
                + (f" {unusable} facts could not be read and were left out." if unusable else ""),
            },
            source_urls=urls,
            attribution="U.S. Securities and Exchange Commission",
            primitives=[
                Observation(
                    id=f"sec:revenue:{cik}:{year['period_end']}",
                    provider=self.provider_id,
                    title=f"{name} revenue, year ending {year['period_end']}",
                    metric="annual_revenue",
                    value=year["revenue"],
                    unit="USD",
                    url=str(year["filing_url"]) if year["filing_url"] else None,
                    identifiers={"cik": cik},
                    dimensions={"period_end": year["period_end"], "label": year["label"]},
                )
                for year in years
            ],
        )

    async def _by_revenue(self, options: SECRevenueScreenOptions) -> AdapterResult:
        year = options.calendar_year()
        files: list[list[RevenueRow]] = []
        urls: list[str] = []
        unread = 0
        for label in SEC_REVENUE_LABELS:
            result = await self._http.get(
                f"{FRAMES_ROOT}/{label}/USD/CY{year}.json",
                allowed_hosts=("data.sec.gov",),
                max_bytes=FRAME_BYTES,
            )
            if result.status_code == 404:
                continue  # An old label has no file for a new year.
            ensure_success(result, provider=self.provider_id)
            rows, unusable = parse_frame(result.json(), label=label, year=year)
            files.append(rows)
            urls.append(result.url)
            unread += unusable
        if not files:
            raise ResourceNotFound(f"The SEC has no revenue file for {year} yet")
        tickers = await self._http.get(SEC_TICKERS_URL, allowed_hosts=("www.sec.gov",))
        ensure_success(tickers, provider=self.provider_id)
        urls.append(tickers.url)
        listed: dict[str, list[str]] = {}
        for cik, _, ticker in company_list(as_object(tickers.json(), context="SEC ticker map"))[0]:
            listed.setdefault(cik, []).append(ticker)
        companies = one_per_company(files)
        for row in companies:
            row.tickers = listed.get(row.cik, [])
        low = options.min_revenue_usd or 0
        high = options.max_revenue_usd
        wanted = f"US-{options.state.upper()}" if options.state else None
        found = [
            row
            for row in join_same_figures(companies)
            if row.revenue >= low
            and (high is None or row.revenue <= high)
            and (row.tickers or not options.listed_only)
            and (wanted is None or row.place == wanted)
        ]
        found.sort(key=lambda row: (-row.revenue, row.cik))
        window = found[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        shown = [row.public() for row in window]
        note = (
            "Revenue as reported for the fiscal year that falls mostly in this calendar year, so "
            "check period_end. A company that files late, reports in another currency or uses an "
            "accounting label of its own, as many banks and insurers do, is missing. Companies "
            "that report the same figure for the same period stand in one row."
        )
        if unread:
            note += f" {unread} rows could not be read and were left out."
        return AdapterResult(
            data={
                "year": year,
                "currency": "USD",
                "companies": cast(JsonValue, shown),
                "count": len(shown),
                "total": len(found),
                "companies_with_revenue_in_files": len(companies),
                "note": note,
            },
            source_urls=urls,
            page=Page(next_cursor=str(end) if end < len(found) else None, total=len(found)),
            attribution="U.S. Securities and Exchange Commission",
            primitives=[
                Observation(
                    id=f"sec:revenue:{row.cik}:{row.period_end}",
                    provider=self.provider_id,
                    title=f"{row.name} revenue, year ending {row.period_end}",
                    metric="annual_revenue",
                    value=row.revenue,
                    unit="USD",
                    url=str(public["filing_url"]),
                    identifiers={"cik": row.cik},
                    dimensions={"period_end": row.period_end, "label": row.label},
                )
                for row, public in zip(window, shown, strict=True)
            ],
        )

    async def _concept(self, options: SECConceptOptions) -> AdapterResult:
        url = (
            f"{SEC_CONCEPT_ROOT}/CIK{options.cik}/{quote(options.taxonomy)}/"
            f"{quote(options.concept)}.json"
        )
        result = await self._http.get(url, allowed_hosts=("data.sec.gov",))
        if result.status_code == 404:
            raise ResourceNotFound(
                f"SEC has no {options.taxonomy}:{options.concept} facts for CIK {options.cik}"
            )
        ensure_success(result, provider=self.provider_id)
        concept = parse_concept(
            as_object(result.json(), context="SEC concept"),
            cik=options.cik,
            taxonomy=options.taxonomy,
            concept=options.concept,
            unit=options.unit,
        )
        facts, note = self._select_form(concept.facts, options.form)
        window = facts[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        data: dict[str, JsonValue] = {
            "company": {"cik": concept.cik, "name": concept.entity_name},
            "concept": {
                "taxonomy": concept.taxonomy,
                "name": concept.concept,
                "label": concept.label,
                "description": concept.description,
            },
            "unit": concept.unit,
            "available_units": cast(JsonValue, concept.available_units),
            "form": options.form,
            "observations": cast(JsonValue, window),
            "count": len(window),
            "total": len(facts),
            "unfiltered_total": len(concept.facts),
            "unusable_fact_count": concept.unusable_fact_count,
            **note,
            "offset": options.offset,
            "limit": options.limit,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=Page(next_cursor=str(end) if end < len(facts) else None, total=len(facts)),
            primitives=[observation_primitive(self.provider_id, concept, row) for row in window],
            attribution="U.S. Securities and Exchange Commission",
        )

    async def _history(self, options: SECFilingsHistoryOptions) -> AdapterResult:
        cik, payload, source_urls = await self._submissions(options.identifier)
        listing, unnamed = older_file_listing(payload)
        chosen, following = select_older_file(listing, options.file, cik=cik)
        name = str(chosen["name"])
        if not name.startswith(f"CIK{cik}-"):
            raise UpstreamError(f"SEC listed {name} for CIK {cik}")
        result = await self._http.get(
            f"{SEC_SUBMISSIONS_ROOT}/{name}", allowed_hosts=("data.sec.gov",)
        )
        ensure_success(result, provider=self.provider_id)
        source_urls.append(result.url)
        entity_name = payload.get("name")
        rows, skipped = older_filing_rows(
            as_object(result.json(), context="SEC older submissions file"),
            cik=cik,
            entity_name=entity_name if isinstance(entity_name, str) else None,
        )
        rows, note = self._select_form(rows, options.form, skipped=skipped)
        if unnamed:
            left_out = f"{unnamed} older files have an unreadable name and are not listed."
            note = {"note": f"{note['note']} {left_out}" if note else left_out}
        window = rows[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        raw_tickers = payload.get("tickers")
        tickers = (
            [item for item in raw_tickers if isinstance(item, str)]
            if isinstance(raw_tickers, list)
            else []
        )
        data: dict[str, JsonValue] = {
            "company": {"cik": cik, "name": entity_name, "tickers": cast(JsonValue, tickers)},
            "file": chosen,
            "next_file": following,
            "available_files": cast(JsonValue, listing),
            "filings": cast(JsonValue, window),
            "count": len(window),
            "total": len(rows),
            "form": options.form,
            "offset": options.offset,
            "limit": options.limit,
            "scope": "older_submissions_file",
            **note,
        }
        return AdapterResult(
            data=data,
            source_urls=source_urls,
            page=Page(next_cursor=str(end) if end < len(rows) else None, total=len(rows)),
            primitives=list(older_filing_primitives(self.provider_id, window, tickers=tickers)),
            attribution="U.S. Securities and Exchange Commission",
        )

    @staticmethod
    def _matches_form(row: dict[str, JsonValue], form: str) -> bool:
        value = row.get("form_type", row.get("form"))
        return isinstance(value, str) and value.upper() == form

    @classmethod
    def _select_form(
        cls, rows: list[dict[str, JsonValue]], form: str | None, *, skipped: int = 0
    ) -> tuple[list[dict[str, JsonValue]], dict[str, JsonValue]]:
        """Rows of one form, and a note on rows that could not be read or matched."""
        notes = [f"{skipped} filings could not be read and were left out."] if skipped else []
        if form is not None:
            unknown = sum(not row.get("form_type", row.get("form")) for row in rows)
            if rows and unknown == len(rows):
                raise UpstreamError(
                    f"SEC gave no form types, so this is not evidence that no {form} exists"
                )
            if unknown:
                notes.append(f"{unknown} records have no form type and were left out.")
            rows = [row for row in rows if cls._matches_form(row, form)]
        return rows, {"note": " ".join(notes)} if notes else {}

    async def _submissions(
        self, raw_identifier: str
    ) -> tuple[str, dict[str, JsonValue], list[str]]:
        """Resolve a ticker or CIK, then fetch its company submissions payload."""
        source_urls: list[str] = []
        identifier = raw_identifier.strip()
        cik: str | None
        if identifier.isdigit():
            cik = identifier.zfill(10)
        else:
            tickers = await self._http.get(
                "https://www.sec.gov/files/company_tickers.json",
                allowed_hosts=("www.sec.gov",),
            )
            ensure_success(tickers, provider=self.provider_id)
            source_urls.append(tickers.url)
            companies, skipped = company_list(as_object(tickers.json(), context="SEC ticker map"))
            symbol = identifier.upper()
            cik = next((cik for cik, _, ticker in companies if ticker == symbol), None)
            if cik is None:
                note = f". {skipped} entries in the list could not be read" if skipped else ""
                raise ResourceNotFound(f"SEC ticker not found: {identifier}{note}")
        result = await self._http.get(
            f"https://data.sec.gov/submissions/CIK{cik}.json",
            allowed_hosts=("data.sec.gov",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"SEC company not found: {identifier}")
        ensure_success(result, provider=self.provider_id)
        source_urls.append(result.url)
        payload = as_object(result.json(), context="SEC company")
        if str(payload.get("cik", "")).zfill(10) != cik:
            raise UpstreamError("SEC submissions returned a different or missing CIK")
        return cik, payload, source_urls
