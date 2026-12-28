"""Task-level searches and compact evidence over the same registered adapters as /scrape."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator
from typing import Annotated, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, ValidationError

from pergamon.contracts import ErrorDetail, ExecuteRequest, ExecuteResponse, Page, SourceProvenance
from pergamon.description_match import search_description
from pergamon.errors import CapabilityNotFound, InvalidOptions, PergamonError
from pergamon.gateway import Gateway
from pergamon.primitives import Place, Primitive, PrimitiveKind
from pergamon.registry import ProviderRegistry

logger = logging.getLogger(__name__)

Topic = Literal[
    "company",
    "papers",
    "datasets",
    "public_spending",
    "clinical",
    "software",
    "organizations",
    "places",
    "jobs",
    "tenders",
    "books",
    "art",
    "literature",
]
Query = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Limit = Annotated[int, Field(ge=1, le=20)]


class ResearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    topic: Topic
    query: Query
    limit: Limit = Field(default=3, description="Maximum records per source")
    providers: list[str] | None = Field(default=None, min_length=1)
    preview: bool = Field(default=False, description="Show exact calls without contacting sources")
    fresh: bool = Field(default=False, description="Bypass cache reads and writes")
    first_available: bool = Field(
        default=False, description="Try indexes in order until one returns a matching record."
    )


class RecordCall(ExecuteRequest):
    model_config = ConfigDict(extra="forbid")
    require_doi: str | None = Field(default=None, min_length=1, max_length=300)
    match_title: Query | None = Field(
        default=None, description="Case-insensitive substring on this provider page before slicing"
    )
    match_description: Query | None = Field(
        default=None,
        description="Find a phrase in full descriptions before slicing. Returns a cited excerpt.",
    )
    start: int = Field(default=0, ge=0, description="Index within the matching provider page")


class RecordsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    calls: list[RecordCall] = Field(min_length=1, max_length=20)
    limit: Limit = Field(default=3, description="Maximum records per call")
    preview: bool = False
    first_available: bool = Field(
        default=False, description="Treat calls as alternatives. Stop after the first match."
    )


class Record(BaseModel):
    id: str
    kind: PrimitiveKind
    title: str
    url: str | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)
    facts: dict[str, JsonValue]
    shortened: list[str] = Field(default_factory=list)
    detail: ExecuteRequest | None = None
    related: list[ExecuteRequest] = Field(default_factory=list)


class NotShown(BaseModel):
    names: list[str] = Field(description="Names only. A field that the limitations name is first.")
    more: int | None = Field(default=None, description="How many further names are not listed.")
    read: str = "execute with the same provider, capability and options returns them."


class SourceResult(BaseModel):
    call: RecordCall
    status: Literal["ready", "ok", "empty", "error"]
    error: ErrorDetail | None = None
    provenance: SourceProvenance | None = None
    elapsed_ms: int | None = None
    page: Page | None = None
    page_records: int | None = None
    matched_records: int | None = None
    limitations: str | None = None
    not_shown: NotShown | None = Field(
        default=None,
        description="Fields that the source gave for these records and that they leave out. A "
        "field that stands beside the rows is listed only if the limitations name it.",
    )
    unsearched: int = Field(default=0, ge=0, description="Records missing a description to search.")
    excluded: int = 0
    incomplete: bool = False
    scope: Literal["recent_submissions"] | None = None
    records: list[Record] = Field(default_factory=list)
    next_call: RecordCall | None = None


class Evidence(BaseModel):
    status: Literal["preview", "complete", "partial", "empty", "failed"]
    sources: list[SourceResult]
    record_count: int
    # Index by canonical DOI, retaining each source's own title, fields and attribution.
    shared_dois: dict[str, list[str]]
    next_calls: list[RecordCall] = Field(default_factory=list)
    retry_calls: list[RecordCall] = Field(default_factory=list)
    guidance: str | None = None


class Search(NamedTuple):
    provider: str
    capability: str
    size: str | None = "limit"
    term: str = "query"


SEARCHES: dict[Topic, tuple[Search, ...]] = {
    "organizations": (
        Search("fr-recherche-entreprises", "companies.search"),
        Search("brreg-enhetsregisteret", "companies.search", term="name"),
        Search("propublica-nonprofits", "organizations.search", None),
        Search("ror", "organizations.search", None),
    ),
    "places": (
        Search("photon", "places.search"),
        Search("openmeteo", "geocoding.search", "count", "name"),
    ),
    "jobs": (
        Search("jobicy", "jobs.search", "count", "tag"),
        Search("remoteok", "jobs.search", term="tag"),
    ),
    "tenders": (
        Search("contracts-finder", "notices.search", "size", "keyword"),
        Search("ted", "notices.search", term="keywords"),
        Search("worldbank-procurement", "notices.search", "rows"),
    ),
    "books": (
        Search("openlibrary", "books.search"),
        Search("loc", "items.search"),
        Search("internetarchive", "items.search"),
    ),
    "art": (
        Search("artic", "artworks.search"),
        Search("clevelandart", "artworks.search"),
    ),
    "literature": (
        Search("openalex", "works.search"),
        Search("doaj", "articles.search"),
        Search("hal", "publications.search"),
        Search("nasa-ntrs", "citations.search"),
        Search("openreview", "notes.search", term="term"),
    ),
    "company": (
        Search("gleif", "lei-records.search"),
        Search("wikidata", "entities.search"),
        Search("usaspending", "awards.search"),
    ),
    "papers": (
        Search("crossref", "works.search"),
        Search("pubmed", "articles.search"),
        Search("europepmc", "articles.search"),
    ),
    "datasets": (
        Search("harvarddataverse", "datasets.search"),
        Search("zenodo", "records.search", "size"),
        Search("datacite", "dois.search", "page_size"),
    ),
    "public_spending": (
        Search("usaspending", "awards.search"),
        Search("federalregister", "documents.search"),
    ),
    "clinical": (Search("clinicaltrials", "studies.search"), Search("pubmed", "articles.search")),
    "software": (
        Search("npmjs", "packages.search"),
        Search("crates", "crates.search"),
        Search("nuget", "packages.search"),
        Search("maven", "artifacts.search"),
    ),
}

GUIDANCE: dict[Topic, str] = {
    "organizations": "Compare legal names and jurisdiction. Follow detail by SIREN, Norwegian "
    "organization number, EIN or ROR ID. A name match alone cannot establish identity.",
    "places": "Check country and region before following a forecast for the returned coordinates.",
    "jobs": "Use a single tag. Credit Jobicy and Remote OK and link to each original posting. "
    "A page of recent listings does not cover all openings.",
    "tenders": "Check eligibility, deadlines and award status in each notice. UK results cover "
    "top hits only. Do not count awarded or expired notices as open opportunities.",
    "books": "Distinguish editions, works and archival items. Check rights on each item.",
    "art": "Credit the museum. Check each object's image rights separately.",
    "literature": "Review papers, technical reports and discussions separately. Compare DOIs. "
    "Use the papers topic for exact DOI lookup.",
    "company": "An empty related list only means no follow-up calls were generated. "
    "Treat names and awards as candidates. Compare legal IDs and addresses. "
    "Open the Wikidata detail, then follow related calls by LEI or CIK. "
    "SEC requires a ticker or CIK and PERGAMON_CONTACT_EMAIL.",
    "datasets": "Repositories may also return publications or other resources. Check each kind.",
    "public_spending": "Treat federal notices and contract awards as distinct records.",
    "clinical": "Trial registrations and publications are separate types of evidence.",
}


def canonical_doi(text: str) -> str | None:
    match = re.fullmatch(
        r"(?:(?:https?://(?:dx\.)?doi\.org/)|doi:\s*)?(10\.\d{4,9}/\S+)", text.strip(), re.I
    )
    return match[1].casefold() if match else None


def _search_term(search: Search, query: str, doi: str | None) -> str:
    if search.term == "tag":
        return query.casefold()
    if doi and search.provider == "europepmc":
        # Exact-field lookup avoids ranking unrelated papers that cite the DOI.
        return "DOI:" + json.dumps(doi, ensure_ascii=False)
    return doi or query


def plan(request: ResearchRequest) -> RecordsRequest:
    searches = SEARCHES[request.topic]
    by_id = {s.provider: s for s in searches}
    selected = request.providers or list(by_id)
    if len(set(selected)) != len(selected) or not set(selected) <= by_id.keys():
        raise InvalidOptions(
            "Select distinct providers for this topic", details={"choices": list(by_id)}
        )
    doi = canonical_doi(request.query) if request.topic == "papers" else None
    calls = [
        RecordCall(
            provider=s.provider,
            capability="works.get" if doi and s.provider == "crossref" else s.capability,
            require_doi=doi,
            options={"doi": doi}
            if doi and s.provider == "crossref"
            else {
                s.term: _search_term(s, request.query, doi),
                **({"result_type": "lite"} if doi and s.provider == "europepmc" else {}),
                **({s.size: request.limit} if s.size else {}),
                **({"field": "entity.legalName"} if s.provider == "gleif" else {}),
            },
            cache_ttl_seconds=0 if request.fresh else None,
        )
        for s in (by_id[key] for key in selected)
    ]
    return RecordsRequest(
        calls=calls, limit=request.limit, preview=request.preview,
        first_available=request.first_available,
    )


# Only follow published identifiers. Names, title similarities and search ranks are not IDs.
_DETAILS = {
    ("connecticut-registry", "businesses.search"): (
        "businesses.get", "ct_business_id", "business_id"
    ),
    ("usaspending-recipients", "recipients.search"): (
        "recipients.get", "recipient_id", "recipient_id"
    ),
    ("cms-provider-metrics", "practices.search"): (
        "practice_clinicians.list", "medicare_pac_id", "pac_id"
    ),
    ("nonprofit-filings", "filings.search"): ("organizations.get", "ein", "ein"),
    ("musicbrainz", "releases.search"): ("releases.get", "mbid", "mbid"),
    ("adviews", "commercials.search"): ("commercials.get", "internet_archive", "identifier"),
    ("bluesky", "profiles.search"): ("profiles.get", "bluesky_did", "actor"),
    ("feeds", "feeds.list"): ("feed.read", "alias", "feed"),
    ("oai", "repository.identify"): ("records.list", "site", "site"),
    ("fr-recherche-entreprises", "companies.search"): ("companies.get", "siren", "siren"),
    ("brreg-enhetsregisteret", "companies.search"): (
        "companies.get",
        "organisation_number",
        "organisation_number",
    ),
    ("propublica-nonprofits", "organizations.search"): ("organizations.get", "ein", "ein"),
    ("ror", "organizations.search"): ("organizations.get", "ror", "ror_id"),
    ("opencharities", "organizations.search"): ("organizations.get", "orgid", "orgid"),
    ("uk-findthatcharity", "organizations.search"): ("organizations.get", "orgid", "orgid"),
    ("industry-directories", "listings.search"): ("listings.get", "listing_id", "id"),
    ("openbrewerydb", "breweries.search"): ("breweries.get", "openbrewerydb", "id"),
    ("fdic-banks", "institutions.search"): ("institutions.get", "fdic_cert", "cert"),
    ("fdic-banks", "deposits.branches"): ("institutions.get", "fdic_cert", "cert"),
    ("openlibrary", "books.search"): ("works.get", "openlibrary_work", "work_id"),
    ("loc", "items.search"): ("items.get", "loc_item", "item_id"),
    ("internetarchive", "items.search"): ("items.get", "internet_archive", "identifier"),
    ("artic", "artworks.search"): ("artworks.get", "artic_artwork", "artwork_id"),
    ("clevelandart", "artworks.search"): ("artworks.get", "cleveland_accession", "artwork_id"),
    ("openalex", "works.search"): ("works.get", "source_id", "id"),
    ("doaj", "articles.search"): ("articles.get", "source_id", "id"),
    ("hal", "publications.search"): ("publications.get", "source_id", "id"),
    ("nasa-ntrs", "citations.search"): ("citations.get", "source_id", "id"),
    ("sec", "companies.search"): ("companies.get", "cik", "identifier"),
    ("crossref", "articles.search"): ("works.get", "doi", "doi"),
    ("crossref", "journals.works"): ("works.get", "doi", "doi"),
    ("crossref", "works.references"): ("works.get", "doi", "doi"),
    ("crossref", "works.updates"): ("works.get", "doi", "doi"),
    ("crossref", "works.search"): ("works.get", "doi", "doi"),
    ("pubmed", "articles.search"): ("articles.get", "pmid", "pmid"),
    ("gleif", "lei-records.search"): ("lei-records.get", "lei", "lei"),
    ("wikidata", "entities.search"): ("entities.get", "wikidata", "id"),
    ("usaspending", "awards.search"): ("awards.get", "generated_internal_id", "award_id"),
    ("sam-opportunities", "notices.search"): ("notices.get", "notice_id", "notice_id"),
    ("fedramp-marketplace", "products.search"): ("products.get", "fedramp_id", "fedramp_id"),
    ("clinicaltrials", "studies.search"): ("studies.get", "nct", "nct_id"),
    ("datacite", "dois.search"): ("dois.get", "doi", "doi"),
}


_DIRECTORY_PROFILE_PROVIDERS = frozenset({"allbiz", "bbb", "yellowpages"})


def _directory_detail(
    registry: ProviderRegistry | None, call: RecordCall, item: Primitive
) -> ExecuteRequest | None:
    """One profiles.get follow-up by the exact published URL of the same directory.

    The URL is validated against the registered profile options, so a search card
    whose link cannot be read as a profile of that directory is never followed.
    """
    if (
        registry is None
        or call.provider not in _DIRECTORY_PROFILE_PROVIDERS
        or item.provider != call.provider
        or call.capability != "businesses.search"
        or not isinstance(item.url, str)
    ):
        return None
    try:
        _, descriptor = registry.capability(call.provider, "profiles.get")
        options = descriptor.input_model.model_validate({"url": item.url})
    except (CapabilityNotFound, ValidationError):
        return None
    return ExecuteRequest(
        provider=call.provider,
        capability="profiles.get",
        options=options.model_dump(mode="json"),
    )


def _detail(
    call: RecordCall, item: Primitive, registry: ProviderRegistry | None = None
) -> ExecuteRequest | None:
    if (directory := _directory_detail(registry, call, item)) is not None:
        return directory
    if (call.provider, call.capability) == ("us-reports", "cases.search"):
        return ExecuteRequest(
            provider=call.provider, capability="cases.get",
            options={k: item.attributes[k] for k in ("volume", "case_file_id")},
        )
    if (call.provider, call.capability) == ("wa-bills", "bills.get"):
        return ExecuteRequest(
            provider=call.provider, capability="bills.history",
            options={
                "biennium": item.identifiers["biennium"],
                "bill_number": int(item.identifiers["bill_number"]),
                "bill_id": item.identifiers["bill_id"],
            },
        )
    if call.provider == "uk-find-a-tender" and call.capability != "notices.get":
        # The id holds the notice number, and for a contract also the number of the award.
        return ExecuteRequest(
            provider=call.provider,
            capability="notices.get",
            options={"notice": item.id.split(":")[1]},
        )
    if call.provider == "fec-committees" and "totals_reported" not in item.attributes:
        return ExecuteRequest(
            provider=call.provider, capability="totals.search",
            options={
                "committee_id": item.identifiers["fec_committee_id"],
                "cycle": item.attributes["cycle"],
            },
        )
    if call.provider.startswith("portal-") and (key := item.identifiers.get("row_dataset")):
        return ExecuteRequest(
            provider=call.provider,
            capability="records.query",
            options={"dataset_id": key, "limit": 3},
        )
    if (call.provider, call.capability) == ("feeds", "pypi.releases"):
        return ExecuteRequest(
            provider="pypi",
            capability="releases.get",
            options={key: item.identifiers[key] for key in ("project", "version")},
        )
    if (call.provider, call.capability) == ("itunes", "apps.search"):
        return ExecuteRequest(
            provider="itunes", capability="apps.get",
            options={
                "app_id": int(item.identifiers["itunes_id"]),
                "country": item.identifiers["store_country"],
            },
        )
    if call.provider == "greenhouse" and call.capability == "jobs.list":
        job_id = item.attributes.get("id")
        if isinstance(job_id, int):
            return ExecuteRequest(
                provider="greenhouse",
                capability="jobs.get",
                options={
                    "board_token": call.options["board_token"],
                    "job_id": job_id,
                    "include_content": True,
                },
            )
    if call.provider == "europepmc" and call.capability == "articles.search":
        source, external_id = item.attributes.get("source"), item.attributes.get("id")
        if isinstance(source, str) and isinstance(external_id, str):
            return ExecuteRequest(
                provider="europepmc",
                capability="articles.get",
                options={"id": external_id, "source": source},
            )
    mapping = _DETAILS.get((call.provider, call.capability))
    if mapping:
        capability, key, option = mapping
        value = item.identifiers.get(key)
        if value and key == "ein":
            value = value.replace("-", "")
        if value:
            return ExecuteRequest(
                provider=call.provider, capability=capability, options={option: value}
            )
    return None


def _related(item: Primitive) -> list[ExecuteRequest]:
    if item.provider == "contracts-finder":
        notice_id = item.attributes.get("buyer_notice_id")
        if isinstance(notice_id, str):
            return [
                ExecuteRequest(
                    provider=item.provider,
                    capability="notices.buyer_contacts",
                    options={"notice_id": notice_id},
                )
            ]
    newest = item.attributes.get("newest_notice")
    if item.provider == "uk-find-a-tender" and isinstance(newest, str):
        return [
            ExecuteRequest(
                provider=item.provider, capability="notices.get", options={"notice": newest}
            )
        ]
    if (
        item.provider == "gleif"
        and item.attributes.get("has_head_office_record") is True
        and (lei := item.identifiers.get("lei"))
    ):
        return [
            ExecuteRequest(
                provider=item.provider, capability="lei-records.parents", options={"lei": lei}
            )
        ]
    if item.provider == "crossref" and (doi := canonical_doi(item.identifiers.get("doi", ""))):
        return [
            ExecuteRequest(provider="crossref", capability=cap, options={"doi": doi})
            for cap in ("works.updates", "works.references")
        ]
    if item.provider == "eonet" and (category := item.identifiers.get("category")):
        return [
            ExecuteRequest(
                provider="eonet",
                capability="events.list",
                options={"category": category, "limit": 3},
            )
        ]
    if isinstance(item, Place) and item.provider in {
        "photon",
        "openmeteo",
        "zippopotam",
        "noaa-coops",
        "usgs-water",
    }:
        if (
            station := item.identifiers.get("coops_station")
        ) and item.place_type == "coops_waterlevels_station":
            return [
                ExecuteRequest(
                    provider="noaa-coops",
                    capability="water_level.observations",
                    options={"station": station},
                )
            ]
        if site := item.identifiers.get("usgs_site"):
            return [
                ExecuteRequest(
                    provider="usgs-water",
                    capability="readings.latest",
                    options={"monitoring_location_id": site},
                )
            ]
        if item.latitude is not None and item.longitude is not None:
            return [
                ExecuteRequest(
                    provider="openmeteo",
                    capability="forecast.get",
                    options={"latitude": item.latitude, "longitude": item.longitude},
                )
            ]
    if (
        item.provider == "fdic-banks"
        and item.kind == "organization"
        and (cert := item.identifiers.get("fdic_cert"))
    ):
        return [
            ExecuteRequest(
                provider="fdic-banks",
                capability="locations.search",
                options={"cert": cert, "limit": 3},
            )
        ]
    if item.provider == "sec" and item.kind == "organization":
        if cik := item.identifiers.get("cik"):
            return [
                ExecuteRequest(
                    provider="sec", capability=operation, options={"identifier": cik, "limit": 3}
                )
                for operation in ("filings.search", "filings.history")
            ]
    if item.provider != "wikidata":
        return []
    calls = []
    if lei := item.identifiers.get("lei"):
        calls.append(
            ExecuteRequest(provider="gleif", capability="lei-records.get", options={"lei": lei})
        )
    if cik := item.identifiers.get("cik"):
        calls.append(
            ExecuteRequest(
                provider="sec", capability="filings.search", options={"identifier": cik, "limit": 3}
            )
        )
    return calls


# These adapters say what their records cannot prove in one plain "note".
_NOTED_SOURCES = frozenset({
    "fmcsa-fleets", "sec-form-d", "census-business-counts", "census-government-units",
    "dotgov-domains", "fedramp-marketplace", "cms-ownership", "sec-fulltext", "sam-opportunities",
    "us-lobbying",
    "grants-gov", "job-ad-tools",
    "france-bodacc", "census-geocoder",
    "fda-device-registrations", "all-the-places", "wordpress-plugins",
    "pcaob-form-ap", "us-schools", "state-company-registers",
    "uk-company-lists", "uk-find-a-tender",
    "epa-plants", "cms-care-compare", "cms-open-payments", "faa-aircraft", "sam-gov",
    "irs-tax-preparers", "ncua-credit-unions",
    "form5500-services", "epa-facilities", "occupation-titles",
    "crux-popularity", "census-business-dynamics",
    "connecticut-registry", "sba-loans",
    "domain-registration",
    "nonprofit-filings", "cms-provider-metrics",
    "yc-companies", "email-domain-lists", "warn-notices", "private-deals",
    "fda-inspections", "osha-violations", "hrsa-340b", "electric-utilities",
    "faa-charter-operators",
    "asbestos-contractors", "cms-hospital-affiliations", "food-plant-inspections",
    "rental-managers", "sec-form-adv", "sec-revenue-screens", "state-ucc-liens", "uscg-vessels",
    "allbiz", "bbb", "yellowpages", "company-site", "layoff-notices", "osha-enforcement",
})

_NOTED_CALLS = frozenset({
    "pest_control_licenses.search", "trade_licenses.search", "companies.by_revenue",
    "advisers.funds",
})

# These check rows after they read them, so a page without a match can still have a next one. Their
# cursor stands only where there is more to read.
_CHECKED_AFTER_READING = frozenset({
    ("fr-recherche-entreprises", "companies.market"),
    ("adviews", "commercials.search"),
    ("industry-directories", "listings.search"),
    ("sec-form-adv", "advisers.search"),
    ("sec-fulltext", "filings.search"),
    ("epa-facilities", "facilities.search"),
    ("grants-gov", "opportunities.search"),
    ("warn-notices", "layoffs.search"),
    ("osha-violations", "inspections.search"),
    ("france-bodacc", "notices.search"),
    ("sam-gov", "opportunities.search"),
    ("version-docs", "readthedocs.versions"),
    ("job-ad-tools", "employers.search"),
    ("odh-stays", "accommodations.search"),
    ("odh-stays", "operating_seasons.search"),
})

# Promote only named, decision-relevant fields. Keep arbitrary upstream attributes out.
_SOURCE_FACTS = {
    "fmcsa-fleets": (
        "power_units", "count_warning", "total_trucks", "straight_trucks", "equipment",
        "counts_note", "measures_not_given", "usdot_status", "buses", "drivers", "cdl_drivers",
        "counts_filed", "registered", "dba_name", "phone", "operation", "hazmat", "annual_miles",
        "annual_miles_year", "safety_rating",
        "authority_count", "active_authority_count", "authorities", "insurance",
        "operating_area", "private_fleet", "mover_evidence",
    ),
    "layoff-notices": (
        "company", "state", "address", "city", "county", "workers", "workers_as_written",
        "notice_date", "received_date", "notice_month", "effective_date", "effective_until",
        "action", "reason", "industry", "is_update", "notice_link", "check", "gives",
    ),
    "osha-enforcement": (
        "opened", "closed", "reason", "scope", "subject", "violations", "violations_by_type",
        "fines_usd", "first_fines_usd", "employees_at_site", "naics", "owner", "company",
    ),
    "hrsa-health-centers": (
        "clinics", "clinics_by_use", "sites_as_of", "patients", "report_year", "physicians_fte",
        "hidden", "kind", "record_systems",
    ),
    "employer-registers": (
        "count", "count_from", "count_to", "counts", "count_is", "count_reason", "as_of", "city",
        "state",
    ),
    "hotel-operators": (
        "hotels", "hotels_in_country", "count_is", "rooms", "rooms_reason", "states",
    ),
    "fmcsa-safer": (
        "power_units", "counts_note", "measures_not_given", "drivers", "mcs150_form_date",
        "mcs150_mileage", "usdot_status",
        "operating_authority_status", "dba_name", "phone",
    ),
    "sec-form-d": (
        "issuer_match", "amount_sold_usd", "amount_offered_usd", "amount_remaining_usd",
        "first_sale_date", "investor_count", "revenue_range", "industry", "investment_fund_type",
        "is_amendment", "officers_and_directors", "issuer_city", "issuer_state", "issuer_phone",
        "business_locations", "details_error",
    ),
    "census-business-counts": (
        "naics", "industry", "area_name", "year", "min_employees", "locations", "is_minimum",
        "could_be_up_to", "company_employees", "overlaps_other_rows", "firms", "total_employees",
        "annual_payroll_usd",
    ),
    "census-government-units": (
        "unit_type", "state", "county", "population", "population_year", "enrollment",
        "enrollment_year", "domain", "contact_title", "contact_title_note", "address",
        "address_note", "active",
    ),
    "dotgov-domains": (
        "suborganization", "domain_type", "city", "state", "security_email",
        "security_email_note", "listed_on",
    ),
    "fedramp-marketplace": (
        "status", "authorized_on", "impact_level", "certification_class", "agency_count",
        "expired_agency_count", "agencies", "sales_email", "small_business", "product_count",
        "expired_product_count", "parent_agency", "contacts", "names_label", "contact_name",
        "contact_email", "contact_label", "address", "accredited_since", "current_product_count",
    ),
    "cms-ownership": (
        "facility", "facility_state", "ccn", "owner", "owner_type", "owner_title", "role_text",
        "percent", "since", "owner_address", "owner_note", "private_equity", "reit",
        "effective_date", "change_type_text",
        "buyer", "seller", "chain", "enrollment_id", "party", "party_note", "party_trade_name",
        "party_titles", "party_address", "services", "organization_types",
    ),
    "sam-opportunities": (
        "notice_type", "solicitation_number", "department", "agency", "office", "deadline",
        "deadline_note", "set_aside", "naics", "state", "state_note", "place_of_performance",
        "contacts", "awardee", "awardee_note", "awardee_street",
        "awardee_city", "awardee_state", "awardee_address_note", "award_amount",
    ),
    "sec-fulltext": (
        "ticker", "form", "filed", "period", "items", "matched_documents", "filing_index_url",
    ),
    "yc-companies": (
        "status", "batch", "stage", "team_size", "is_hiring", "industry", "subindustry",
        "locations", "former_names", "domain", "launched_at", "matched_on",
    ),
    "email-domain-lists": (
        "kind", "personal_mail", "why", "registered_domain", "public_suffix", "subdomain",
        "suffix_operator", "platform_domain", "given",
    ),
    "nonprofit-filings": (
        "title", "roles", "status", "total_pay", "pay_from_organization", "service", "amount",
        "purpose", "relation", "ownership_share", "features", "tax_year", "tax_period_end",
        "revenue", "expenses", "assets", "employees", "principal_officer", "phone", "website",
        "address", "address_note", "person_note", "reported_by", "match",
    ),
    "cms-provider-metrics": (
        "specialty", "medicare_patients", "services", "clinicians", "physicians",
        "clinicians_all_states", "in_asked_specialty", "phone", "phone_label", "ownership", "beds",
        "operating_rooms", "number_of_facilities", "average_overall_5_star_rating",
        "total_number_of_fines",
    ),
    "usaspending-recipients": (
        "rank", "amount", "amount_last_12_months", "amount_last_12_months_as_parent", "is_parent",
        "label", "other_names", "parent_companies", "subaward_type", "fiscal_year", "amount_check",
        "prime_recipient", "prime_award_amount", "awarding_sub_agency", "naics",
    ),
    "domain-registration": (
        "registered", "registered_at", "expires_at", "age_years", "age_days", "registrar",
        "status", "status_meanings", "name_servers",
    ),
    "connecticut-registry": (
        "status", "sub_status", "business_type", "registered", "industry", "naics_code", "email",
        "email_label", "address", "address_label", "mailing_address", "woman_owned",
        "veteran_owned", "minority_owned", "role", "party_type", "business_address", "lien_type",
        "filed", "lapses", "lapse_label", "debtor_count", "secured_party_count", "filing_count",
    ),
    "sba-loans": (
        "loan_amount", "approval_date", "status", "industry", "naics_code", "franchise",
        "jobs_supported", "employees_reported", "loan_date", "forgiven_amount", "business_age",
        "lender", "term_months", "initial_interest_rate_percent", "borrower_label", "rank",
        "loans", "total_amount", "average_amount", "percent_of_loans", "newest_approval_date",
    ),
    "crux-popularity": (
        "month", "places", "status", "change", "address", "busiest_places", "busiest_address",
        "other_addresses_total",
    ),
    "census-business-dynamics": (
        "year", "industry", "new_firms", "new_firm_share_percent", "closed_firms", "firms",
        "locations", "jobs", "net_jobs", "net_jobs_percent", "jobs_added", "jobs_lost",
        "new_locations", "closed_locations", "firm_age", "share_of_firms_percent",
    ),
    "form5500-services": (
        "employer", "plan_name", "plan_types", "plan_year_start", "plan_year_end",
        "active_participants", "industry", "address", "phone", "benefits_paid_from", "insurance",
        "policies", "service_providers", "auditor", "signed_for_plan", "signer_label",
        "filed_date",
    ),
    "epa-facilities": (
        "status", "in_violation_now", "quarters_in_violation_of_12", "last_inspection_date",
        "last_violation_notice_date", "last_penalty_date", "last_penalty_usd",
        "penalties_5_years_usd", "toxic_releases_lb", "greenhouse_gas_metric_tons", "industries",
        "parent_company", "reporting_year", "contacts", "parent_companies", "people_served_count",
        "owner", "type", "contact", "report_url",
    ),
    "occupation-titles": (
        "onet_code", "soc_code", "job_family", "function", "seniority", "description", "in_demand",
        "products", "url",
    ),
    "irs-tax-preparers": (
        "firm", "business_name", "credentials", "phone", "phone_may_be_personal", "website",
        "street_address", "address_may_be_home", "city", "state", "preparers", "firms",
        "firms_with_one_preparer", "rank",
    ),
    "ncua-credit-unions": (
        "change", "total_assets_usd", "members", "deposits_usd", "loans_usd",
        "employees_full_time", "branches", "asset_growth_percent", "member_growth_percent",
        "net_worth_ratio_percent", "chief_executive", "phone", "website", "website_as_published",
        "vendor_sites",
        "now_at_its_address", "type", "credit_union", "street", "hours",
    ),
    "uk-company-lists": (
        "size", "size_reported_for", "company_number", "industries", "address",
        "responsible_person", "median_hourly_pay_gap_percent", "submitted_late", "reporting_year",
        "statement_url", "imports", "exports", "products", "products_total", "trader_id",
    ),
    "uk-find-a-tender": (
        "stage", "status", "organization", "buyer_contact", "contact_label", "value", "currency",
        "deadline", "suppliers", "awarded_on", "start_date", "end_date", "latest_end_date",
        "extension", "how_to_apply", "suitable_for_small_business", "location", "notice_type",
        "reference", "changes", "value_including_vat", "value_is_with_vat", "is_newest_notice",
        "newest_notice", "newest_deadline",
    ),
    "us-schools": (
        "students", "phone", "chief_administrator", "chief_administrator_title", "website",
        "staff", "finance", "students_per_teacher", "enrollment_change_percent", "child_poverty",
        "low_income_percent", "school_count", "district", "type", "grades", "address", "tuition",
        "school_year",
    ),
    "state-company-registers": (
        "register_state", "status", "registered", "business_type", "legal_name", "address",
        "place_label", "agents", "principals", "chief_executive", "former_names", "role",
        "company", "filing_count", "name_match", "status_since", "status_label", "trade_names",
    ),
    "pcaob-form-ap": (
        "firm", "partner", "partner_label", "auditor_since_period", "partner_since_period",
        "old_firm", "new_firm", "old_partner", "new_partner", "change_filed", "period_end",
        "office_city", "office_state", "signed_by", "signer_title", "signer_phone", "signer_email",
        "signer_label", "clients_now", "gained", "lost", "net", "issuer_type",
    ),
    "fda-device-registrations": (
        "company", "contact", "device_name", "trade_name", "decision", "decision_date",
        "device_type", "activities", "owner_operator", "official_correspondent", "us_agent",
        "brand_names", "device_types", "listings", "establishment", "devices", "city", "state",
        "address", "registration_status", "registered_through", "specialty", "establishments",
    ),
    "all-the-places": (
        "brand", "branch", "kind", "status", "street", "city", "state", "zip", "phone", "email",
        "hours", "locations", "store_number", "website", "opened_on", "opening_date",
        "closing_date", "operator", "crawl_date", "categories", "country", "stated_by_chain",
        "warnings", "openstreetmap_places_worldwide",
    ),
    "wordpress-plugins": (
        "maker", "installs_band", "active_installs", "total_installs_band", "total_installs",
        "website", "last_updated", "possibly_abandoned", "business_model", "open_support_threads",
        "support_threads", "plugins_count", "website_domains", "version", "added",
        "downloads_all_time",
    ),
    "epa-plants": (
        "address", "parent_company", "marked_closed", "site_type", "operating_status",
        "reporting_year", "chemicals", "epa_registry_id",
    ),
    "cms-care-compare": (
        "overall_rating", "beds", "residents_per_day", "hospital_type", "ownership", "chain",
        "homes_in_chain", "legal_name", "changed_owner_last_12_months", "staffing_rating",
        "nursing_staff_turnover_percent", "fines", "fines_usd", "emergency_services", "phone",
        "data_date",
    ),
    "faa-aircraft": (
        "aircraft", "jets", "helicopters", "latest_registration", "owner_type", "make", "model",
        "year_built", "aircraft_class", "seats", "registered", "registration_expires",
    ),
    "faa-charter-operators": (
        "aircraft", "certificate", "certified_for", "aircraft_of_this_model", "models",
        "tail_numbers",
    ),
    "electric-utilities": (
        "ownership", "customers_connected", "customers_supplied", "revenue_usd",
        "sales_megawatthours", "summer_peak_megawatts", "winter_peak_megawatts", "states",
        "counties_served", "year",
    ),
    "sam-gov": (
        "agency", "notice_type", "posted", "deadline", "set_aside", "naics",
        "place_of_performance", "contacts", "solicitation_number", "dba_name", "cage_code",
        "registered", "registration_expires", "excluded_from_contracts", "website",
        "primary_naics", "business_types", "sba_certifications",
    ),
    "france-bodacc": (
        "event", "published_on", "kind", "name", "town", "postal_code", "department_name",
        "price_eur", "parties", "businesses", "court", "legal_form", "address", "managers",
        "managers_label", "activity", "registered_in", "notices_by_kind", "deed",
    ),
    "census-geocoder": (
        "county", "city", "state", "metro_area", "congressional_district", "school_districts",
        "state_senate_district", "state_house_district", "county_subdivision", "census_tract",
        "zip_area",
    ),
    "grants-gov": (
        "title", "number", "status", "agency", "closes", "days_left", "posted", "who_can_apply",
        "award_floor", "award_ceiling", "total_funding", "contact", "description",
    ),
    "job-ad-tools": (
        "product", "vendor", "category", "how_named", "sentence", "job_title", "posted", "link",
        "company", "ads", "jobs",
    ),
    "sec-form-adv": (
        "crd_number", "aum", "discretionary_aum", "account_count", "employees",
        "registration_status", "firm_type", "advises_private_funds", "filing_date", "phone",
    ),
    "sec-revenue-screens": (
        "revenue_usd", "year", "period_start", "period_end", "xbrl_tag", "same_figure_reported_by",
    ),
    "state-ucc-liens": (
        "filing_number", "filing_type", "filing_type_name", "transaction_type", "status",
        "filed_date", "filed_label", "lapse_date", "terminated", "lapse_label", "debtors",
        "debtor_label", "debtor_address", "secured_parties", "assigned_by", "collateral",
        "name_match",
    ),
    "uscg-vessels": (
        "official_number", "call_sign", "hin", "service_type", "service_status", "flag",
        "build_year", "name_match",
    ),
    "cms-hospital-affiliations": (
        "facility_type", "facility_ccn", "hospital_name", "hospital_city", "hospital_state",
        "hospital_type", "ownership", "overall_rating",
    ),
    "asbestos-contractors": (
        "license_number", "license_type", "status", "expiration_date", "city", "phone",
        "licensing_state", "agency",
    ),
    "food-plant-inspections": (
        "activities", "size", "grant_date", "phone", "dbas", "recall_reason",
    ),
    "rental-managers": (
        "properties_in_register", "units_in_register", "units_missing_for", "rooms_in_register",
        "count_is", "role", "register", "place", "zip_code", "licence", "licensing_state", "match",
        "manager", "owner", "units", "units_are_for", "units_on_licence", "rooms",
        "registered_until", "current", "expires", "status", "number", "kind", "city", "state",
        "assisted_units", "property_type", "units_not_split_for", "names_withheld",
    ),
    "warn-notices": (
        "company", "state", "address", "city", "county", "employees_affected",
        "employees_as_written", "notice_date", "received_date", "notice_month", "effective_date",
        "effective_until", "effective_as_written", "layoff_type", "reason", "industry",
        "is_update", "source_url", "check", "gives",
    ),
    "private-deals": (
        "company", "amount", "round", "led_by", "buyer", "bought", "seller", "announced",
        "cleared", "headline", "not_in_headline", "names_a_listed_company", "link",
    ),
    "us-lobbying": (
        "client", "firm", "amount", "period", "quarters", "issues", "agencies", "lobbyists",
        "firms", "total", "state", "new_client",
    ),
    "fda-inspections": (
        "last_inspection", "last_result", "inspections", "official_action_inspections",
        "inspections_with_citations", "ended", "result", "areas", "products", "details",
        "citations_posted", "rule", "problem", "program", "firm", "street", "zip",
    ),
    "osha-violations": (
        "open_date", "close_date", "case_status", "reason", "scope", "subject",
        "violations_known", "violation_count", "violations_by_type", "total_current_penalty",
        "total_initial_penalty", "employees_at_site", "naics_code", "owner", "establishment_name",
    ),
    "hrsa-340b": (
        "status", "site", "group", "kind", "started", "ended", "end_reason", "street", "zip",
        "medicare_number", "grant_number", "npis", "parent_id", "other_sites_in_program",
        "contract_pharmacies", "last_edited",
    ),
    "osha-ita": (
        "establishment_name", "annual_average_employees", "total_hours_worked", "year_filing_for",
    ),
    "dol-form5500": ("active_participants", "total_participants", "plan_year", "plan_name"),
    "census-boundaries": (
        "land_area_square_meters", "water_area_square_meters", "geometry_type",
        "geometry_summary", "geometry_request", "vintage_note",
    ),
    "fec-committees": (
        "committee_type", "committee_type_label", "cycle", "coverage_end_date", "currency",
        "totals_reported", "total_receipts", "total_disbursements", "cash_close_of_period",
    ),
    "musicbrainz": (
        "artist_credit", "date", "date_precision", "country", "formats", "labels", "track_count",
        "release_title", "release_date", "release_date_precision", "release_country",
        "disc_position", "track_number", "track_position", "duration_ms", "duration_status",
        "recording_duration_ms", "tracks_listed", "tracks_complete",
    ),
    "us-reports": (
        "court", "is_us_supreme_court", "decision_date", "decision_date_precision",
        "official_citation", "official_citation_matches_opening_page", "same_opening_page_count",
        "case_file_id", "first_page", "volume", "metadata_available", "pdf_url",
    ),
    "wa-bills": (
        "status", "status_action_date", "status_history_line", "status_conflict",
        "active", "introduced_date", "action_date", "sequence",
    ),
    "govuk-search": ("rank", "organisations", "es_score", "public_timestamp"),
    "listed-homes": ("date_acquired", "applications_open", "applications_close", "status",
                     "unit_count", "addresses", "development_type"),
    "epo-patents": ("applicants", "publication_date", "grant_date", "filing_date", "citation"),
    "odh-stays": ("city", "category", "max_persons", "license", "start", "stop", "overlaps_window"),
    "version-docs": ("module", "version", "release", "commit_or_ref", "requested_version"),
    "bluesky": ("followers_count", "counts_retrieved_at", "posts_count", "topic_evidence"),
    "steam-reviews": ("total_reviews", "total_positive", "total_negative", "review_score_desc",
                      "voted_up", "language", "created_at"),
    "edgar-snapshot": ("snapshot_revision",),
    "business-licenses": (
        "status", "legal_form", "registration_date", "status_code", "license_type_code",
        "license_type", "effective_date", "expiration_date", "suspend_date", "specialty",
        "specialty_code", "business_type", "license_number", "license_status", "status_label",
        "status_changed_on", "in_force", "name_match", "location_end_date",
        "last_inspected_on",
    ),
    "cms-hospitals": (
        "beds", "bed_measure", "beds_total", "beds_hospital", "beds_adults_peds", "bed_note",
        "fiscal_year_begin", "fiscal_year_end", "report_year", "facility_type", "county",
    ),
    "fdic-banks": (
        "institution_name", "report_date", "year", "state", "main_office",
        "deposits_units", "domestic_deposits_thousand_usd", "office_name", "office_number",
        "service_type", "office_established", "office_acquired", "as_of", "name_match", "employees",
        "employees_as_of",
    ),
    "openbrewerydb": ("phone", "address"),
    "usaspending": ("last_modified_date", "modifications", "name_match"),
    "sec": ("match", "tickers", "filed", "form", "start", "end", "accession_number"),
    "crossref": (
        "subject_doi", "direction", "source", "found_in", "cited_by_doi", "doi_asserted_by",
        "year", "date_source", "date_precision", "cited_by_count",
    ),
    "employer-pages": (
        "organization", "trading_name",
        "business_city", "business_street", "business_postal_code", "application_url", "office_url",
    ),
    "oai": ("protocolVersion", "granularity", "earliestDatestamp", "deletedRecord"),
    "openrouter": ("context_length", "prompt_price", "completion_price"),
    "github": (
        "stargazers_count", "forks_count", "open_issues_count", "language", "default_branch",
        "archived", "license_spdx", "created_at", "pushed_at", "release_name", "tag_name",
    ),
    "openverse": (
        "creator_url", "license", "license_version", "license_url", "attribution", "source",
        "image_url", "width", "height",
    ),
    "npmjs": ("version", "license", "maintainer_handles"),
    "dictionaryapi": ("meanings", "phonetic", "sourceUrls"),
    "gutendex": ("epub", "media_type", "copyright", "languages"),
    "pokeapi": ("types", "abilities", "height_dm", "weight_hg", "stats"),
    "pypi": ("version", "license_expression", "requires_python", "yanked"),
    "nuget": ("downloads",),
    "crates": ("max_version", "max_stable_version", "downloads", "updated_at"),
    "openfoodfacts": (
        "ingredients_text", "ingredients_analysis_tags", "labels_tags", "lang", "allergens_tags",
        "nutrition_data_per", "serving_size", "nutriments",
    ),
    "openbeautyfacts": ("ingredients_text", "quantity", "categories"),
    "aviationweather": (
        "temperature_c", "dewpoint_c", "wind_speed_kt", "wind_direction_deg", "visibility",
        "altimeter_hpa", "latitude", "longitude",
    ),
    "itunes": (
        "artist", "album", "released_at", "publisher", "version", "bundle_id", "average_rating",
        "rating_count", "price", "currency", "podcast_name", "podcast_id", "guid", "duration_ms",
    ),
    "jolpica-f1": ("points", "position", "team"),
    "contracts-finder": (
        "buyer",
        "deadline",
        "status",
        "region",
        "buyer_notice_id",
        "contact_email",
        "contact_email_domain",
        "notice_ocid",
        "contact_scope",
    ),
    "adviews": (
        "advertiser",
        "product",
        "medium",
        "era_label",
        "first_year",
        "last_year",
        "date_precision",
        "category",
        "source_archive",
    ),
    "gleif": (
        "alternative_legal_names",
        "role",
        "status",
        "child_lei",
        "parent_lei",
        "category",
        "relationship_type",
        "relationship_status",
        "record_status",
        "periods",
        "exception_reason",
        "exception_reference",
        "failure_code",
        "failure_message",
        "country",
        "registration_status",
        "entity_status",
        "record_found",
        "entity_category",
        "last_updated",
        "head_office_lei",
        "has_head_office_record",
    ),
    "fr-recherche-entreprises": (
        "status",
        "legal_form",
        "registration_date",
        "naf",
        "naf25",
        "size_category",
        "register_updated",
        "department",
        "local_siret",
        "local_commune",
        "local_postal_code",
        "local_is_head_office",
        "local_open_establishments",
        "local_closed_establishments",
        "local_establishments_truncated",
        "head_office_department",
        "head_office_in_department",
        "open_establishments_nationwide",
        "local_sirets",
        "status_note",
        "ceased_on",
        "establishments",
        "establishments_open",
        "head_office_status",
        "head_office_closed_on",
    ),
    "brreg-enhetsregisteret": (
        "status", "status_note", "legal_form", "registration_date", "bankrupt_since", "winding_up",
        "winding_up_since", "forced_dissolution", "forced_dissolution_since", "deleted_on",
    ),
    "finland-prh": ("status", "legal_form", "registration_date", "proceedings"),
    "cpsc": (
        "units_as_printed", "units", "units_by_product", "firms", "companies", "last_published",
    ),
    "ted": ("buyer", "buyer_country", "deadline", "publication_number"),
    "worldbank-procurement": ("project", "reference", "country", "deadline", "status"),
    "artic": ("medium", "place_of_origin", "department", "classification", "artwork_type"),
    "clevelandart": ("technique", "license_status", "department", "object_type"),
    "loc": ("access_restricted",),
    "openalex": ("cited_by_count",),
    "noaa-coops": ("distance_km",),
    "usgs-water": ("distance_km", "site_type_code"),
    "allbiz": (
        "phone", "phones", "raw_phones", "fax", "toll_free", "emails", "position",
        "address", "city", "state", "country", "postal_code",
        "primary_category", "categories", "naics_codes",
        "employee_range", "annual_sales_range", "founded", "business_age",
        "rating", "review_count", "is_verified", "active", "distance",
        "social_links", "hours", "additional_information", "source_url",
    ),
    "bbb": (
        "phone", "email", "position", "address", "city", "state", "postal_code",
        "country", "latitude", "longitude", "legal_name", "categories",
        "category_slug", "rating", "accredited", "accreditation_status",
        "accreditation_valid_from", "complaints_last_3_years", "customer_reviews",
        "founding_date", "service_areas", "social_links", "source_url",
    ),
    "yellowpages": (
        "phone", "phones", "emails", "address", "city", "state", "postal_code",
        "country", "latitude", "longitude", "categories", "rating",
        "review_count", "reviews", "years_in_business", "founding_date",
        "hours", "social_links", "directory_page", "source_url",
    ),
    "industry-directories": (
        "directory", "directory_name", "publisher", "homepage", "trade_name", "phone", "email",
        "license", "size", "county", "services", "manager", "parent", "facts",
        "bought_data", "possible_matches", "from_other_lists", "table_updated_at",
    ),
    **{
        p: ("status", "legal_form", "registration_date")
        for p in (
            "brasilapi",
            "eu-vies",
            "finra-brokercheck",
            "uk-findthatcharity",
            "opencharities",
            "propublica-nonprofits",
            "ror",
        )
    },
}

# What stands beside or in place of ``website``. Every source uses these names for the same thing.
_SITE_FACTS = ("web_page", "website_text", "website_note")


def clue_word(token: str) -> str:
    """Fold a basic plural without turning 'Paris' into 'Pari'."""
    word = token.casefold()
    if len(word) > 4 and not word.endswith(("is", "ss", "us")):
        return word.removesuffix("s")
    return word


def _passage(text: str, query: str) -> str | None:
    """One contiguous extract supporting terms missing from the compact lead."""

    def terms(s: str) -> set[str]:
        return {clue_word(word) for word in re.findall(r"\w{3,}", s)}

    words = terms(query) - terms(text[:359])
    if not words:
        return None
    best = None
    coverage = 0
    for match in re.finditer(r"\w+", text):
        start = match.start()
        if start < 359 or clue_word(match[0]) not in words:
            continue
        left = text.rfind(" ", start - 111, start)
        right = text.rfind(" ", start, start + 250)
        excerpt = text[left + 1 if left >= 0 else start : right if right > start else start + 250]
        count = len(words.intersection(terms(excerpt)))
        if count > coverage:
            best, coverage = excerpt, count
            if coverage == len(words):
                break
    return best


_MAILBOX_KEYS = frozenset({"email", "emails", "sales_email", "security_email", "contact_email"})
_MAILBOX_MAX_LENGTH = 254
_MAILBOX_LIMIT = 5


def _bound_mailboxes(key: str, value: JsonValue, shortened: list[str]) -> JsonValue | None:
    """Keep mailboxes whole; slicing an address could leave a plausible fake."""
    if isinstance(value, str):
        if len(value) <= _MAILBOX_MAX_LENGTH:
            return value
        shortened.append(key)
        return None
    if isinstance(value, list):
        keep: list[JsonValue] = [
            v for v in value if isinstance(v, str) and len(v) <= _MAILBOX_MAX_LENGTH
        ]
        if len(keep) != len(value) or len(keep) > _MAILBOX_LIMIT:
            shortened.append(key)
        return keep[:_MAILBOX_LIMIT] if keep else None
    return None


def _with_values(value: JsonValue) -> JsonValue:
    """Leave out each group in which every value is null. A place in a list has a meaning."""
    if isinstance(value, list):
        return [v if (held := _with_values(v)) is None else held for v in value]
    if not isinstance(value, dict) or not value:
        return value
    kept = {name: _with_values(v) for name, v in value.items()}
    if all(v is None for v in kept.values()):
        return None
    return {name: v for name, v in kept.items() if v is not None or value[name] is None}


def _compact(
    call: RecordCall,
    item: Primitive,
    columns: tuple[str, ...] = (),
    *,
    registry: ProviderRegistry | None = None,
    blank: set[str] | None = None,
) -> Record:
    """The short form of one record. ``blank`` collects the facts that lose a group of nulls."""
    shortened: list[str] = []

    def clip(name: str, value: JsonValue) -> JsonValue:
        if isinstance(value, str) and len(value) > 360:
            shortened.append(name)
            return value[:359] + "…"
        if isinstance(value, list):
            limit = 10 if name == "labels" and "artwork_type" in columns else 5
            if len(value) > limit:
                shortened.append(name)
            return [clip(name, v) for v in value[:limit]]
        if isinstance(value, dict):
            return {k: clip(name, v) for k, v in value.items()}
        return value

    values = item.model_dump(
        mode="json",
        exclude_none=True,
        exclude_defaults=True,
        exclude={"attributes", "id", "kind", "provider", "title", "identifiers", "url"},
    )
    if "date_display" in columns or (
        call.provider == "crossref" and call.capability == "articles.search"
    ):
        display = item.attributes.get("date_display")
        if item.provider == "datacite":
            display = item.attributes.get("publicationYear")
        elif item.provider == "pubmed":
            display = item.attributes.get("pubdate")
        elif item.provider == "europepmc":
            display = item.attributes.get("firstPublicationDate") or item.attributes.get("pubYear")
        elif item.provider in {"doaj", "hal"}:
            display = item.attributes.get("year")
        if isinstance(display, (str, int)) and re.fullmatch(
            r"[0-9]{4}(?:-(?:0[1-9]|1[0-2]))?", str(display)
        ):
            values["published_at"] = str(display)
            values["date_precision"] = "year" if len(str(display)) == 4 else "month"
    facts = {
        k: clip(k, v)
        for k, v in values.items()
        if v != item.title and (k == "summary" or v != values.get("summary"))
    }
    if item.provider.startswith("portal-"):
        for key in ("license", "columns"):
            if key in item.attributes:
                facts[key] = clip(key, item.attributes[key])
    if item.provider == "wikipedia" and "history_excerpt" in columns:
        body = item.attributes.get("extract")
        if isinstance(body, str) and (
            heading := re.search(r"(?mi)^==[ \t]*History[ \t]*==[ \t]*$", body)
        ):
            section = re.split(r"(?m)^==[^=]", body[heading.end() :], maxsplit=1)[0].strip()
            if section:
                facts["history_excerpt"] = clip("history_excerpt", section)
    if item.provider == "internetarchive" and "collection" in columns:
        collections = item.attributes.get("collections")
        if isinstance(collections, list) and "gutenberg" in collections:
            facts["collection"] = "gutenberg"
    for key in (*_SOURCE_FACTS.get(item.provider, ()), *_SITE_FACTS, *columns):
        if (value := item.attributes.get(key)) is not None:
            if key in _MAILBOX_KEYS:
                if (bounded := _bound_mailboxes(key, value, shortened)) is None:
                    continue
                facts[key] = bounded
                continue
            older = item.attributes.get("older_sizes")
            if key == "size" and isinstance(older, list) and isinstance(value, dict):
                # The same number stands beside it under the name that says what it counts.
                value = {name: amount for name, amount in value.items() if name not in older}
            if item.provider == "pokeapi" and key == "stats" and isinstance(value, list):
                value = {
                    str(stat["name"]): score
                    for entry in value if isinstance(entry, dict)
                    and isinstance((stat := entry.get("stat")), dict)
                    and isinstance(stat.get("name"), str)
                    and isinstance((score := entry.get("base_stat")), int)
                }
            if item.provider == "openfoodfacts" and key == "nutriments":
                if not isinstance(value, dict):
                    continue
                value = {
                    name: amount
                    for name, amount in value.items()
                    if name.endswith(("_100g", "_unit", "_serving"))
                    and name.split("_", 1)[0]
                    in {
                        "energy-kcal",
                        "fat",
                        "proteins",
                        "salt",
                        "sugars",
                        "carbohydrates",
                        "fiber",
                    }
                }
            if item.provider == "npmjs" and key == "maintainer_handles":
                if not isinstance(value, list):
                    continue
                names: list[JsonValue] = [
                    v for v in value if isinstance(v, str) and re.fullmatch(r"[\w.-]+", v)
                ]
                if len(names) != len(value):
                    shortened.append(key)
                value = names
            if item.provider == "wikipedia" and key == "extract" and isinstance(value, str):
                if passage := _passage(value, str(call.options.get("query", ""))):
                    facts[key] = passage
                    shortened.append(key)
                continue
            held = _with_values(value)
            if blank is not None and held != value:
                blank.add(key)
            if held is not None:
                facts[key] = clip(key, held)
    return Record(
        id=item.id,
        kind=item.kind,
        title=item.title,
        url=item.url,
        identifiers=item.identifiers,
        facts=facts,
        shortened=list(dict.fromkeys(shortened)),
        detail=_detail(call, item, registry),
        related=_related(item),
    )


# This explains the numbers of a record and is mostly the same for a whole page.
_SAID_ONCE = "counts_note"


def _say_once(records: list[Record]) -> str | None:
    """Take the most common of these texts out of the records, so that the source says it once.

    A record with another text keeps its own.
    """
    said = [text for one in records if isinstance(text := one.facts.get(_SAID_ONCE), str)]
    if not said or len(said) < len(records):
        return None
    text, times = Counter(said).most_common(1)[0]
    if times == 1 or text.endswith("…"):
        return None
    for record in records:
        if record.facts[_SAID_ONCE] == text:
            del record.facts[_SAID_ONCE]
    own = "" if times == len(records) else f"For each record without its own {_SAID_ONCE}: "
    return f"{own}{text.removesuffix('.')}."


_NAMES_LENGTH = 300


def name_left_out(names: Collection[str], read: str | None = None) -> NotShown | None:
    """As many of these names as fit, and how many more there are."""
    listed: list[str] = []
    room = _NAMES_LENGTH  # Quotes and commas count too.
    for name in names:
        if (size := len(name) + 4) <= room:
            listed.append(name)
            room -= size
    if not names:
        return None
    how = {"read": read} if read else {}
    return NotShown(names=listed, more=len(names) - len(listed) or None, **how)


def _leaves(value: JsonValue, name: str = "") -> Iterator[tuple[str, JsonValue]]:
    """Every single value inside, each with the name that it stands under."""
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from _leaves(inner, key)
    elif isinstance(value, list):
        for inner in value:
            yield from _leaves(inner, name)
    elif value not in (None, ""):
        yield name, value


def _told_names(record: Record) -> set[str]:
    """The facts of a record, also those that stand under dimensions."""
    under = record.facts.get("dimensions")
    return {*record.facts, *(under if isinstance(under, dict) else ())}


def _of_its_row(
    rows: list[tuple[set[str], dict[str, JsonValue]]], record: Record, limits: str
) -> list[str]:
    """Fields that the row of a record has and that neither the record nor ``limits`` tells.

    Each row comes with the values that stand directly in it. The row of a record is the one that
    shares most values with it. Without two of them it is unknown. The last row is the whole
    answer. It counts only with the title of the record in it, or if it holds no list of rows.
    """
    shape: JsonValue = record.model_dump(
        mode="json", include={"id", "title", "url", "identifiers", "facts"}
    )
    told = set(_leaves(shape))
    values = {str(value) for _, value in told if not isinstance(value, bool)}
    text = " ".join(values).casefold()

    def shown(name: str, value: JsonValue) -> bool:
        if isinstance(value, str):
            if " " in value and value.removesuffix(".") in limits:
                return True
            # A date is shown too where a time follows it.
            return bool(re.search(rf"(?<!\w){re.escape(value.casefold())}(?=t\d\d:|\W|$)", text))
        # A small number or a yes can stand for anything, so it needs its own value or name.
        return (name, value) in told if isinstance(value, bool) else str(value) in values

    held, whole = rows[-1]
    if record.title not in held and any(
        isinstance(v, list) and v and isinstance(v[0], dict) for v in whole.values()
    ):
        rows = rows[:-1]
    # A street in the title or the day in a time counts too.
    shared = [
        sum(v in values or (len(v) > 3 and v.casefold() in text) for v in own) for own, _ in rows
    ]
    if max(shared, default=0) < 2:
        return []
    # Of two rows that share as much, the one with the title of the record is its own.
    best = max(range(len(rows)), key=lambda n: (shared[n], record.title in rows[n][0]))
    names = _told_names(record)
    return [
        name
        for name, value in rows[best][1].items()
        if name not in names and not all(shown(*leaf) for leaf in _leaves(value, name))
    ]


def _not_shown(
    data: JsonValue, items: list[Primitive], records: list[Record], limits: str | None
) -> NotShown | None:
    """Name what the shortened records leave out, so that a missing field never reads as unknown."""
    empty: tuple[JsonValue, ...] = (None, "", [], {})
    left: dict[str, None] = {}
    for item, record in zip(items, records, strict=True):
        told = {record.id, record.title, record.url, *record.identifiers.values()}
        for name, value in item.attributes.items():
            same = re.sub(r"\W+", "_", name.casefold())
            if _with_values(value) in empty or {name, same} & _told_names(record):
                continue
            if name == _SAID_ONCE and str(value).removesuffix(".") in (limits or ""):
                continue
            if not (isinstance(value, str) and value in told):
                left[name] = None
    words = set(re.findall(r"\w+", limits or ""))
    if isinstance(data, dict):
        # A note can also explain a field of the whole answer, or of a row and not of its record.
        found = [row for held in data.values() if isinstance(held, list) for row in held[:20]]
        rows = [row for row in (data, *data.values(), *found) if isinstance(row, dict)]
        given = {name for row in rows for name, value in row.items() if value not in empty}
        shown = {name for record in records for name in _told_names(record)}
        left.update(dict.fromkeys(sorted(w for w in words & given - shown if "_" in w)))
        found += [row for held in data.values() if isinstance(held, list) for row in held[20:]]
        own = [
            ({str(value) for value in row.values() if isinstance(value, str | int | float)}, row)
            for row in (*found, *data.values(), data)
            if isinstance(row, dict)
        ]
        for record in records:
            left.update(dict.fromkeys(_of_its_row(own, record, limits or "")))
    return name_left_out(sorted(left, key=lambda one: one not in words))


_MOST_LIMITS = 3


def _table_limits(data: dict[str, JsonValue]) -> tuple[str | None, bool]:
    """What a portal said about its rows, and whether it read only a part of them."""
    scan = data.get("scan")
    held = scan if isinstance(scan, dict) else {}
    notes = [note for note in (data.get("note"), held.get("note")) if isinstance(note, str)]
    return " ".join(notes) or None, held.get("complete") is False or data.get("truncated") is True


def _listing_limits(data: dict[str, JsonValue]) -> tuple[str | None, bool]:
    """What a search of industry directories left open, and what each list leaves out."""
    held = data.get("notes")
    notes = [note for note in held if isinstance(note, str)] if isinstance(held, list) else []
    if data.get("current") is False:
        notes.append("The directory no longer marks this row as current.")
    if isinstance(limits := data.get("limits"), str):
        notes.append(limits)
    reports = data.get("directories")
    read = [one for one in reports if isinstance(one, dict)] if isinstance(reports, list) else []
    giving = [one for one in read if one.get("returned") and one.get("limits")]
    notes += [f"{one['name']}: {one['limits']}" for one in giving[:_MOST_LIMITS]]
    if (more := len(giving) - _MOST_LIMITS) > 0:
        notes.append(f"{more} more lists leave something out too. execute shows limits for each.")
    return " ".join(notes) or None, any(one.get("status") == "failed" for one in read)


def _next(
    registry: ProviderRegistry, call: RecordCall, response: ExecuteResponse, end: int, matches: int
) -> RecordCall | None:
    if end < matches:
        return call.model_copy(update={"start": end})
    cursor = response.page.next_cursor if response.page else None
    filtered = (call.provider, call.capability) in _CHECKED_AFTER_READING
    if not cursor or (not response.primitives and not filtered):
        return None
    _, cap = registry.capability(call.provider, call.capability)
    fields = cap.input_model.model_fields
    candidates = [
        k
        for k in (
            "page_token",
            "cursor",
            "offset",
            "page",
            "page_number",
            "skip",
            "start",
            "resumption_token",
        )
        if k in fields
    ]
    if len(candidates) != 1:
        return None
    key = candidates[0]
    options = {**call.options, key: cursor}
    try:
        validated = cap.input_model.model_validate(options)
    except ValidationError:
        return None
    if validated == cap.input_model.model_validate(call.options):
        return None
    return call.model_copy(
        update={"options": validated.model_dump(mode="json", exclude_unset=True), "start": 0}
    )


def _shared_dois(sources: list[SourceResult]) -> dict[str, list[str]]:
    groups: dict[str, dict[str, str]] = defaultdict(dict)
    for source in sources:
        for record in source.records:
            doi = canonical_doi(record.identifiers.get("doi", ""))
            if doi:
                groups[doi][source.call.provider] = record.id
    return {k: list(v.values()) for k, v in groups.items() if len(v) > 1}


def validate_call(registry: ProviderRegistry, call: RecordCall) -> None:
    registry.validate(call)


class Research:
    def __init__(
        self, registry: ProviderRegistry, gateway: Gateway, timeout: float | Callable[[str], float]
    ) -> None:
        self.registry = registry
        self.gateway = gateway
        self.timeout = timeout

    async def search(self, request: ResearchRequest, request_id: str) -> Evidence:
        result = await self.read(plan(request), request_id)
        result.guidance = GUIDANCE.get(request.topic)
        return result

    async def _one(
        self, call: RecordCall, request: RecordsRequest, request_id: str, columns: tuple[str, ...]
    ) -> SourceResult:
        start = time.monotonic()
        try:
            if request.preview:
                validate_call(self.registry, call)
                return SourceResult(call=call, status="ready")
            timeout = self.timeout(call.provider) if callable(self.timeout) else self.timeout
            async with asyncio.timeout(timeout):
                response = await self.gateway.execute_coalesced(call, request_id=request_id)
            matches = response.primitives
            if call.match_title:
                needle = call.match_title.casefold()
                matches = [item for item in matches if needle in item.title.casefold()]
            unsearched = 0
            excerpts: dict[int, str] = {}
            considered = len(matches)
            if call.match_description:
                found: list[Primitive] = []
                for item in matches:
                    match = search_description(
                        getattr(item, "description", None), call.match_description
                    )
                    if not match.searchable:
                        unsearched += 1
                    elif match.excerpt:
                        found.append(item)
                        excerpts[id(item)] = match.excerpt
                matches = found
            before_doi = len(matches)
            if call.require_doi:
                expected = canonical_doi(call.require_doi) or call.require_doi.casefold()
                matches = [
                    item for item in matches
                    if canonical_doi(item.identifiers.get("doi", "")) == expected
                ]
            page = matches[call.start : call.start + request.limit]
            blank: set[str] = set()
            records = [
                _compact(call, item, columns, registry=self.registry, blank=blank) for item in page
            ]
            for item, record in zip(page, records, strict=True):
                if id(item) in excerpts:
                    record.facts["description_match"] = excerpts[id(item)]
            limits = response.data.get("limitations") if isinstance(response.data, dict) else None
            incomplete = False
            excluded = before_doi - len(matches)
            if isinstance(response.data, dict):
                if call.provider in {"google-trends-rss", "fleet-sales"} or (
                    call.provider == "feeds" and call.capability == "pypi.releases"
                ):
                    limits = response.data.get("scope")
                elif (call.provider, call.capability) == ("fdic-banks", "deposits.branches"):
                    limits = response.data.get("coverage")
                elif call.provider in {"adviews", "us-reports", "usaspending-recipients"}:
                    limits = response.data.get("notes")
                    if call.provider == "us-reports":
                        incomplete = response.data.get("metadata_available") is False
                elif call.provider == "industry-directories":
                    limits, incomplete = _listing_limits(response.data)
                elif call.provider.startswith("portal-"):
                    limits, incomplete = _table_limits(response.data)
                elif call.provider in _NOTED_SOURCES or call.capability in _NOTED_CALLS:
                    limits = response.data.get("note")
                    if call.provider == "company-site":
                        limits = response.data.get("notes")
                        incomplete = response.data.get("status") in {"partly_read", "script_only"}
                    if call.provider == "state-company-registers":
                        incomplete = bool(response.data.get("did_not_answer"))
                elif call.provider == "census-boundaries":
                    limits = response.data.get("caveats")
                elif (call.provider, call.capability) == ("wa-bills", "bills.history"):
                    limits = response.data.get("scope")
                elif call.provider == "fec-committees":
                    limits = response.data.get("scope")
                    lookup = response.data.get("lookup")
                    if isinstance(lookup, dict) and lookup.get("reason"):
                        limits = f"{lookup['reason']} {limits}"
                        incomplete = lookup.get("status") == "ambiguous"
                elif (call.provider, call.capability) == ("musicbrainz", "releases.get"):
                    album = response.data.get("release")
                    if isinstance(album, dict) and album.get("tracks_complete") is False:
                        limits = "The publisher did not supply a complete track list."
                        incomplete = True
                elif (call.provider, call.capability) == ("musicbrainz", "releases.search"):
                    if response.data.get("truncated"):
                        limits = "First matching editions only. Confirm the release ID."
                elif (call.provider, call.capability) == ("gleif", "lei-records.parents"):
                    limits = response.data.get("scope")
                    incomplete = response.data.get("complete") is False
                elif (call.provider, call.capability) == (
                    "fr-recherche-entreprises",
                    "companies.market",
                ):
                    rejected = response.data.get("excluded_count")
                    if isinstance(rejected, int):
                        excluded += rejected
                    limits = (
                        "One page of French legal units with an open local establishment. "
                        "Results exclude natural persons and candidates without local proof. "
                        "A local establishment need not be the head office."
                    )
                    if response.data.get("upstream_total_is_lower_bound"):
                        limits += " The upstream result window is capped."
            if limits is None and isinstance(response.data, dict):
                # Most adapters say here how many rows they could not read, or what a count is.
                limits = response.data.get("note") or response.data.get("notes")
            if isinstance(limits, list):
                limits = " ".join(note for note in limits if isinstance(note, str))
            if call.provider == "sleeper" and isinstance(response.data, dict):
                limits = response.data.get("limits")
            if call.provider == "odh-stays":
                limits = (
                    "Activity seasons do not establish lodging availability."
                    if call.capability == "operating_seasons.search"
                    else "Directory record only. No availability or prices."
                )
            if call.provider == "gleif" and not limits:
                limits = "Registry matches do not establish branch coverage or an employee roster."
            if response.partial or response.provenance.failed_reads:
                note = (
                    "Part of this source could not be read now. Missing rows are unknown, not "
                    "absent. Try the same call again."
                    if response.provenance.retry_helps
                    else "Part of what you asked for was not read. Missing rows are unknown, not "
                    "absent. The same call cannot bring them."
                )
                if names := response.provenance.check_settings:
                    note += (
                        " A publisher answered 401 or 403 to a call with the key in "
                        f"{' and '.join(names)}, so check it."
                    )
                said = response.data.get("warnings") if isinstance(response.data, dict) else None
                if isinstance(said, list):
                    # These name the publisher that failed.
                    lost = [one for one in said if isinstance(one, str)]
                    note = " ".join((note, *lost[:_MOST_LIMITS]))
                limits = f"{limits} {note}" if isinstance(limits, str) else note
                incomplete = True
            covers = response.data.get("covers") if isinstance(response.data, dict) else None
            if isinstance(covers, str) and covers not in str(limits):
                said_so = f"{covers.removesuffix('.')}."
                limits = f"{said_so} {limits}" if isinstance(limits, str) else said_so
            if unsearched:
                note = (
                    "No listing exposes a description. The phrase could not be checked."
                    if unsearched == considered
                    else f"The phrase was checked in {considered - unsearched} of {considered} "
                    "listings. The rest expose no description."
                )
                limits = f"{limits} {note}" if isinstance(limits, str) else note
                incomplete = True
            if once := _say_once(records):
                limits = f"{limits} {once}" if isinstance(limits, str) else once
            if blank:
                note = (
                    f"Left out of {' and '.join(sorted(blank))}: each group without a value at "
                    "the source. Such a group is unknown, not zero."
                )
                limits = f"{limits} {note}" if isinstance(limits, str) else note
            following = _next(self.registry, call, response, call.start + len(page), len(matches))
            if following and not records:
                note = "No record on this page fits, but the list has more. next_call goes on."
                limits = f"{limits} {note}" if isinstance(limits, str) else note
            limits = limits if isinstance(limits, str) else None
            return SourceResult(
                limitations=limits,
                not_shown=_not_shown(response.data, page, records, limits),
                call=call,
                status="ok" if records else "empty",
                records=records,
                provenance=response.provenance,
                page=response.page,
                page_records=len(response.primitives),
                matched_records=(
                    len(matches)
                    if (call.match_title or call.match_description or call.require_doi)
                    and not (unsearched and unsearched == considered)
                    else None
                ),
                unsearched=unsearched,
                excluded=excluded,
                incomplete=incomplete,
                scope="recent_submissions"
                if (call.provider, call.capability) == ("sec", "filings.search")
                else None,
                elapsed_ms=round((time.monotonic() - start) * 1000),
                next_call=following,
            )
        except ValidationError as exc:
            error = ErrorDetail(
                code="invalid_options",
                message="Check capability options",
                details=[{"location": list(e["loc"]), "message": e["msg"]} for e in exc.errors()],
            )
        except PergamonError as exc:
            error = ErrorDetail.from_exception(exc)
        except TimeoutError:
            error = ErrorDetail(
                code="deadline_exceeded", message="Source deadline exceeded", retryable=True
            )
        except Exception:
            logger.exception(
                "Failed record call %s %s/%s", request_id, call.provider, call.capability
            )
            error = ErrorDetail(code="internal_error", message="Unexpected source failure")
        return SourceResult(
            call=call,
            status="error",
            error=error,
            elapsed_ms=round((time.monotonic() - start) * 1000),
        )

    async def read(
        self, request: RecordsRequest, request_id: str, *, columns: tuple[str, ...] = ()
    ) -> Evidence:
        sources: list[SourceResult] = []
        if request.first_available and not request.preview:
            for index, call in enumerate(request.calls):
                source = await self._one(call, request, f"{request_id}:{index}", columns)
                sources.append(source)
                if source.records:
                    break
        else:
            sources = list(
                await asyncio.gather(
                    *(
                        self._one(call, request, f"{request_id}:{index}", columns)
                        for index, call in enumerate(request.calls)
                    )
                )
            )
        count = sum(len(s.records) for s in sources)
        errors = sum(s.status == "error" for s in sources)
        status: Literal["preview", "complete", "partial", "empty", "failed"]
        if request.preview:
            status = "preview" if not errors else "failed"
        elif errors or any(s.incomplete for s in sources):
            status = "partial" if count else "failed"
        else:
            status = "complete" if count else "empty"
        return Evidence(
            status=status,
            sources=sources,
            record_count=count,
            shared_dois=_shared_dois(sources),
            next_calls=[s.next_call for s in sources if s.next_call],
            retry_calls=[
                s.call
                for s in sources
                if (s.error and s.error.retryable)
                or (s.provenance and s.provenance.failed_reads and s.provenance.retry_helps)
            ],
        )
