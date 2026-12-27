from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from manifest_publication import published_examples, reject_claimed
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import JsonValue, TypeAdapter

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.manifest import load_manifests
from pergamon.primitives import PRIMITIVE_ADAPTER
from pergamon.providers.portals import publishers

AUTH_CASES = {
    ("edgar-snapshot", "issuers.search"): {
        "env": "PERGAMON_FILINGS_DIR",
        "options": {"ticker": "AAPL"},
    },
    ("edgar-snapshot", "filings.history"): {
        "env": "PERGAMON_FILINGS_DIR",
        "options": {"cik": "320193", "form": "10-K", "filed_to": "2002-12-31", "limit": 5},
    },
    ("edgar-snapshot", "financials.concept"): {
        "env": "PERGAMON_FILINGS_DIR",
        "options": {"cik": "320193", "concept": "AccountsPayableCurrent", "unit": "USD",
                    "form": "10-K", "limit": 5},
    },
    ("dol-form5500", "plans.search"): {
        "env": "PERGAMON_LAKEHOUSE_DIR",
        "options": {"query": "Acme", "state": "TX", "limit": 5},
    },
    ("osha-ita", "establishments.search"): {
        "env": "PERGAMON_LAKEHOUSE_DIR",
        "options": {"query": "Acme", "state": "TX", "limit": 5},
    },
    ("faa-aircraft", "owners.search"): {
        "env": "PERGAMON_LAKEHOUSE_DIR",
        "options": {"state": "TX", "aircraft_class": "jet", "min_aircraft": 3, "limit": 5},
    },
    ("faa-aircraft", "aircraft.search"): {
        "env": "PERGAMON_LAKEHOUSE_DIR",
        "options": {"aircraft_class": "jet", "registered_since": "2026-01-01", "limit": 5},
    },
    ("sam-gov", "opportunities.search"): {
        "env": "PERGAMON_SAM_API_KEY",
        "options": {"title": "roof", "limit": 3},
    },
    ("sam-gov", "contractors.search"): {
        "env": "PERGAMON_SAM_API_KEY",
        "options": {"name": "Leidos"},
    },
    ("osha-enforcement", "inspections.search"): {
        "env": "PERGAMON_DOL_API_KEY",
        "options": {"state": "OH", "naics": "238", "opened_from": "2024-01-01", "limit": 3},
    },
    ("osha-enforcement", "inspections.get"): {
        "env": "PERGAMON_DOL_API_KEY",
        "options": {"inspection_number": "306953084"},
    },
    ("hrsa-340b", "entities.search"): {
        "env": "PERGAMON_LAKEHOUSE_DIR",
        "options": {"state": "OH", "group": "hospital", "main_sites_only": True, "limit": 5},
    },
    ("hrsa-340b", "entities.get"): {
        "env": "PERGAMON_LAKEHOUSE_DIR",
        "options": {"id_340b": "DSH010005"},
    },
    ("courtlistener", "opinions.search"): {
        "env": "PERGAMON_COURTLISTENER_TOKEN",
        "options": {"query": "privacy"},
    },
    ("openstates", "bills.search"): {
        "env": "PERGAMON_OPENSTATES_API_KEY",
        "options": {"jurisdiction": "ca", "query": "housing"},
    },
    ("nps", "parks.search"): {
        "env": "PERGAMON_NPS_API_KEY",
        "options": {"query": "yellowstone", "limit": 2},
        "demo": "DEMO_KEY",
    },
    ("nps", "alerts.list"): {
        "env": "PERGAMON_NPS_API_KEY",
        "options": {"limit": 2},
        "demo": "DEMO_KEY",
    },
    ("regulations", "documents.search"): {
        "env": "PERGAMON_REGULATIONS_API_KEY",
        "options": {"query": "broadband", "limit": 5},
        "demo": "DEMO_KEY",
    },
}

Resolver = Callable[["LiveContext"], Awaitable[dict[str, JsonValue]]]


@dataclass(frozen=True)
class Case:
    provider: str
    capability: str
    options: dict[str, JsonValue] = field(default_factory=dict)
    resolve: Resolver | None = None


class LiveFailure(RuntimeError):
    pass


class RateLimited(LiveFailure):
    """The gateway already applied its retry policy. Do not multiply it here."""


def save_case(path: Path, receipt: dict[str, JsonValue]) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(receipt, ensure_ascii=False) + "\n")


def get_path(value: JsonValue, path: str) -> JsonValue | None:
    current: JsonValue | None = value
    for part in path.split("."):
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if 0 <= index < len(current) else None
        else:
            return None
    return current


def require_path(value: JsonValue, path: str) -> JsonValue:
    result = get_path(value, path)
    if result is None:
        raise LiveFailure(f"Missing path {path} in {str(value)[:200]}")
    return result


class LiveContext:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.cache: dict[str, JsonValue] = {}
        self.calls = 0
        self.rate_limits: dict[str, str] = {}
        self.sizes: dict[str, tuple[int, int]] = {}

    async def call(
        self,
        provider: str,
        capability: str,
        options: dict[str, JsonValue],
    ) -> JsonValue:
        key = json.dumps(
            {"provider": provider, "capability": capability, "options": options},
            sort_keys=True,
            separators=(",", ":"),
        )
        if key in self.cache:
            return self.cache[key]
        if provider in self.rate_limits:
            raise RateLimited(f"Skipped after {provider} HTTP 429. {self.rate_limits[provider]}")
        payload = {
            "provider": provider,
            "capability": capability,
            "options": options,
            "cache_ttl_seconds": 300,
        }
        response = await self.client.post("/v1/scrape", json=payload)
        self.calls += 1
        if response.status_code == 429:
            delay = response.headers.get("retry-after", "unspecified")
            self.rate_limits[provider] = f"Retry-After {delay}"
            raise RateLimited(f"{provider}/{capability} HTTP 429. {self.rate_limits[provider]}")
        try:
            body = response.json()
        except json.JSONDecodeError as exc:
            raise LiveFailure(
                f"{provider}/{capability}: non-JSON HTTP {response.status_code}"
            ) from exc
        if response.status_code != 200 or body.get("success") is not True:
            raise LiveFailure(
                f"{provider}/{capability}: HTTP {response.status_code} {body.get('error')}"
            )
        data = body.get("data")
        if data is None or data == {} or data == []:
            raise LiveFailure(f"{provider}/{capability}: empty data")
        provenance = body.get("provenance")
        if not isinstance(provenance, dict):
            raise LiveFailure(f"{provider}/{capability}: missing provenance")
        if not provenance.get("source_urls") and capability != "feeds.list":
            raise LiveFailure(f"{provider}/{capability}: no source URLs")
        upstream_status = provenance.get("upstream_status")
        if not isinstance(upstream_status, int) or not 200 <= upstream_status < 300:
            raise LiveFailure(f"{provider}/{capability}: upstream status {upstream_status}")
        primitives = body.get("primitives")
        if not isinstance(primitives, list) or not primitives:
            raise LiveFailure(f"{provider}/{capability}: no primitives")
        for primitive in primitives:
            PRIMITIVE_ADAPTER.validate_python(primitive)
        # This process has a new in-memory cache. Compare both interfaces on the same
        # actual upstream response, including the identity and order of every displayed row.
        if provenance["cache_hit"] or any("api_key=" in url for url in provenance["source_urls"]):
            raise LiveFailure(f"{provider}/{capability}: stale or unsafe provenance")
        prepared = await self.client.post(
            "/v1/plan", json={"task": f"{provider}:{capability}", "inputs": options}
        )
        prepared.raise_for_status()
        proposed = prepared.json()["calls"]
        assert len(proposed) == 1, prepared.json()["candidates"]
        assert proposed[0]["provider"] == provider and proposed[0]["capability"] == capability
        assert proposed[0]["options"] == options
        compact = await self.client.post("/v1/records", json={"calls": proposed, "limit": 3})
        compact.raise_for_status()
        summary = compact.json()
        source = summary["sources"][0]
        if source["status"] != "ok" or summary["status"] != "complete":
            raise LiveFailure(f"{provider}/{capability}: compact view {source.get('error')}")
        assert source["provenance"]["cache_hit"] is True
        assert source["provenance"]["source_urls"] == provenance["source_urls"]
        assert source["provenance"]["fetched_at"] == provenance["fetched_at"]
        assert source["page_records"] == len(primitives)
        assert summary["record_count"] == min(3, len(primitives))
        assert [(r["id"],r["kind"],r["title"]) for r in source["records"]] == [
            (r["id"],r["kind"],r["title"]) for r in primitives[:3]]
        assert all("attributes" not in r["facts"] for r in source["records"])
        if len(primitives)>3:
            assert source["next_call"]["start"] == 3
        self.sizes[key] = (len(response.content), len(compact.content))
        self.cache[key] = body
        return body

    async def first(
        self, provider: str, capability: str, options: dict[str, JsonValue], path: str
    ) -> JsonValue:
        body = await self.call(provider, capability, options)
        return require_path(body, path)


async def resolve_crossref_work(ctx: LiveContext) -> dict[str, JsonValue]:
    doi = await ctx.first(
        "crossref",
        "works.search",
        {"query": "retrieval augmented generation", "limit": 1},
        "data.items.0.DOI",
    )
    return {"doi": str(doi)}


async def resolve_hn_item(ctx: LiveContext) -> dict[str, JsonValue]:
    item_id = await ctx.first(
        "hackernews", "feed.list", {"feed": "top", "limit": 1}, "data.items.0.id"
    )
    return {"id": int(item_id)}


async def resolve_hn_user(ctx: LiveContext) -> dict[str, JsonValue]:
    username = await ctx.first(
        "hackernews", "feed.list", {"feed": "top", "limit": 1}, "data.items.0.by"
    )
    return {"username": str(username)}


async def resolve_pubmed_get(ctx: LiveContext) -> dict[str, JsonValue]:
    pmid = await ctx.first(
        "pubmed", "articles.search", {"query": "asthma", "limit": 1}, "data.ids.0"
    )
    return {"pmid": str(pmid)}


async def resolve_europepmc_get(ctx: LiveContext) -> dict[str, JsonValue]:
    source = await ctx.first(
        "europepmc", "articles.search", {"query": "asthma", "limit": 1}, "data.records.0.source"
    )
    external_id = await ctx.first(
        "europepmc", "articles.search", {"query": "asthma", "limit": 1}, "data.records.0.id"
    )
    return {"source": str(source), "id": str(external_id)}


async def resolve_arxiv_get(ctx: LiveContext) -> dict[str, JsonValue]:
    arxiv_id = await ctx.first(
        "arxiv",
        "papers.search",
        {"query": "all:electron", "limit": 1},
        "data.entries.0.id",
    )
    return {"id": str(arxiv_id)}


async def resolve_clinical_get(ctx: LiveContext) -> dict[str, JsonValue]:
    nct_id = await ctx.first(
        "clinicaltrials",
        "studies.search",
        {"query": "asthma", "limit": 1},
        "data.studies.0.protocolSection.identificationModule.nctId",
    )
    return {"nct_id": str(nct_id)}


async def resolve_federal_document(ctx: LiveContext) -> dict[str, JsonValue]:
    number = await ctx.first(
        "federalregister",
        "documents.search",
        {"query": "broadband", "limit": 1},
        "data.documents.0.document_number",
    )
    return {"document_number": str(number)}


async def resolve_usaspending_award(ctx: LiveContext) -> dict[str, JsonValue]:
    award_id = await ctx.first(
        "usaspending",
        "awards.search",
        {"query": "broadband", "limit": 1},
        "data.awards.0.generated_internal_id",
    )
    return {"award_id": str(award_id)}


async def resolve_npi_get(ctx: LiveContext) -> dict[str, JsonValue]:
    number = await ctx.first(
        "npi",
        "providers.search",
        {"last_name": "Smith", "state": "CA", "limit": 1},
        "data.results.0.number",
    )
    return {"number": str(number)}


async def resolve_gleif_get(ctx: LiveContext) -> dict[str, JsonValue]:
    lei = await ctx.first(
        "gleif",
        "lei-records.search",
        {"query": "Apple", "limit": 1},
        "data.records.0.attributes.lei",
    )
    return {"lei": str(lei)}


async def resolve_greenhouse_get(ctx: LiveContext) -> dict[str, JsonValue]:
    job_id = await ctx.first("greenhouse", "jobs.list", {"board_token": "stripe"}, "data.jobs.0.id")
    return {"board_token": "stripe", "job_id": int(job_id)}


async def resolve_lever_get(ctx: LiveContext) -> dict[str, JsonValue]:
    posting_id = await ctx.first(
        "lever", "postings.list", {"site": "leverdemo", "limit": 1}, "data.postings.0.id"
    )
    return {"site": "leverdemo", "posting_id": str(posting_id)}


async def resolve_smartrecruiters_get(ctx: LiveContext) -> dict[str, JsonValue]:
    posting_id = await ctx.first(
        "smartrecruiters",
        "postings.list",
        {"company": "smartrecruiters", "limit": 1},
        "data.postings.0.id",
    )
    return {"company": "smartrecruiters", "posting_id": str(posting_id)}


async def resolve_workable_get(ctx: LiveContext) -> dict[str, JsonValue]:
    shortcode = await ctx.first(
        "workable", "jobs.list", {"account": "busright"}, "data.jobs.0.shortcode"
    )
    return {"account": "busright", "shortcode": str(shortcode)}


async def resolve_workday_get(ctx: LiveContext) -> dict[str, JsonValue]:
    path = await ctx.first(
        "workday",
        "jobs.search",
        {
            "tenant": "nvidia",
            "wd": 5,
            "site": "NVIDIAExternalCareerSite",
            "search_text": "engineer",
            "limit": 2,
        },
        "data.jobs.0.externalPath",
    )
    return {"tenant": "nvidia", "wd": 5, "site": "NVIDIAExternalCareerSite", "path": str(path)}


async def resolve_bamboohr_get(ctx: LiveContext) -> dict[str, JsonValue]:
    job_id = await ctx.first("bamboohr", "jobs.list", {"company": "zendesk"}, "data.jobs.0.id")
    return {"company": "zendesk", "id": str(job_id)}


async def resolve_pinpoint_get(ctx: LiveContext) -> dict[str, JsonValue]:
    job_id = await ctx.first("pinpoint", "jobs.list", {"tenant": "portnox"}, "data.jobs.0.id")
    return {"tenant": "portnox", "id": str(job_id)}


async def resolve_wordpress_post(ctx: LiveContext) -> dict[str, JsonValue]:
    post_id = await ctx.first(
        "wordpress", "posts.search", {"site": "a4m", "per_page": 1}, "data.posts.0.id"
    )
    return {"site": "a4m", "id": int(post_id)}


async def resolve_wordpress_page(ctx: LiveContext) -> dict[str, JsonValue]:
    page_id = await ctx.first(
        "wordpress", "pages.search", {"site": "a4m", "per_page": 1}, "data.pages.0.id"
    )
    return {"site": "a4m", "id": int(page_id)}


async def resolve_wikipedia_page(ctx: LiveContext) -> dict[str, JsonValue]:
    title = await ctx.first(
        "wikipedia", "pages.search", {"query": "Ada Lovelace", "limit": 1}, "data.pages.0.title"
    )
    return {"title": str(title)}


async def resolve_wikidata_entity(ctx: LiveContext) -> dict[str, JsonValue]:
    entity_id = await ctx.first(
        "wikidata", "entities.search", {"query": "Ada Lovelace", "limit": 1}, "data.entities.0.id"
    )
    return {"id": str(entity_id)}


async def resolve_ckan_package(ctx: LiveContext) -> dict[str, JsonValue]:
    package_id = await ctx.first(
        "ckan",
        "packages.search",
        {"site": "sanjose", "query": "permits", "rows": 1},
        "data.packages.0.id",
    )
    return {"site": "sanjose", "id": str(package_id)}


async def resolve_ckan_datastore(ctx: LiveContext) -> dict[str, JsonValue]:
    body = await ctx.call(
        "ckan", "packages.search", {"site": "sanjose", "query": "permits", "rows": 100}
    )
    packages = get_path(body, "data.packages")
    if isinstance(packages, list):
        for package in packages:
            if not isinstance(package, dict):
                continue
            resources = package.get("resources")
            if not isinstance(resources, list):
                continue
            for resource in resources:
                if isinstance(resource, dict) and resource.get("datastore_active"):
                    return {"site": "sanjose", "resource_id": str(resource["id"]), "limit": 2}
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            "https://data.sanjoseca.gov/api/3/action/package_search",
            params={"q": "*:*", "rows": 100},
        )
        payload = response.json()
    for package in payload.get("result", {}).get("results", []):
        for resource in package.get("resources", []):
            if resource.get("datastore_active"):
                return {"site": "sanjose", "resource_id": str(resource["id"]), "limit": 2}
    raise LiveFailure("No CKAN DataStore resource found")


async def resolve_gbif_species(ctx: LiveContext) -> dict[str, JsonValue]:
    key = await ctx.first(
        "gbif", "species.search", {"query": "Quercus", "limit": 1}, "data.results.0.key"
    )
    return {"key": int(key)}


async def resolve_gbif_occurrence(ctx: LiveContext) -> dict[str, JsonValue]:
    key = await ctx.first(
        "gbif", "occurrences.search", {"taxon_key": 2435099, "limit": 1}, "data.results.0.key"
    )
    return {"key": int(key)}


async def resolve_datacite_get(ctx: LiveContext) -> dict[str, JsonValue]:
    doi = await ctx.first(
        "datacite", "dois.search", {"query": "climate", "page_size": 1}, "data.records.0.id"
    )
    return {"doi": str(doi)}


async def resolve_zenodo_get(ctx: LiveContext) -> dict[str, JsonValue]:
    record_id = await ctx.first(
        "zenodo", "records.search", {"query": "climate", "size": 1}, "data.records.0.id"
    )
    return {"id": int(record_id)}


async def resolve_uniprot_get(ctx: LiveContext) -> dict[str, JsonValue]:
    accession = await ctx.first(
        "uniprot",
        "proteins.search",
        {"query": "gene:BRCA2", "size": 1},
        "data.results.0.primaryAccession",
    )
    return {"accession": str(accession)}


async def resolve_chembl_get(ctx: LiveContext) -> dict[str, JsonValue]:
    chembl_id = await ctx.first(
        "chembl",
        "molecules.search",
        {"query": "aspirin", "limit": 1},
        "data.molecules.0.molecule_chembl_id",
    )
    return {"chembl_id": str(chembl_id)}


async def resolve_brewery_get(ctx: LiveContext) -> dict[str, JsonValue]:
    brewery_id = await ctx.first(
        "openbrewerydb",
        "breweries.search",
        {"query": "ale", "limit": 1},
        "data.breweries.0.id",
    )
    return {"id": str(brewery_id)}


async def resolve_devto_get(ctx: LiveContext) -> dict[str, JsonValue]:
    article_id = await ctx.first(
        "devto", "articles.search", {"tag": "python", "limit": 1}, "data.articles.0.id"
    )
    return {"id": int(article_id)}


async def resolve_inaturalist_observations(ctx: LiveContext) -> dict[str, JsonValue]:
    taxon_id = await ctx.first(
        "inaturalist", "taxa.search", {"query": "Quercus", "limit": 1}, "data.taxa.0.id"
    )
    return {"taxon_id": int(taxon_id), "limit": 2}


async def resolve_oai_record(ctx: LiveContext) -> dict[str, JsonValue]:
    return {"site": "oapen", "identifier": "oai:library.oapen.org:20.500.12657/60401"}


def expansion_cases(batches: set[str] | None = None) -> list[Case]:
    model = TypeAdapter(list[ExecuteRequest])
    return [
        Case(call.provider, call.capability, call.options)
        for file in sorted(Path(__file__).with_name("cases").glob("*.json"))
        if batches is None or file.stem in batches
        for call in model.validate_json(file.read_bytes())
    ]


def portal_cases() -> list[Case]:
    tests = []
    for pub in publishers():
        tests.append(Case(pub.id, "datasets.search", {"limit": 2}))
        if pub.sample:
            tests.append(Case(pub.id, "datasets.describe", {"dataset_id": pub.sample}))
            tests.append(Case(pub.id, "records.query", {"dataset_id": pub.sample, "limit": 2}))
    return tests


def cases() -> list[Case]:
    """Every live case: the declared ones plus one per example of a published manifest."""
    declared = declared_cases()
    published = published_examples(load_manifests())
    reject_claimed(
        published, {(case.provider, case.capability) for case in declared} | set(AUTH_CASES)
    )
    return [
        *declared,
        *(Case(item.provider, item.capability, item.options) for item in published),
    ]


def declared_cases() -> list[Case]:
    return [
        *expansion_cases(),
        *portal_cases(),
        Case("sleeper", "leagues.weekly_matchups", {"league_id": "289646328504385536", "week": 1}),
        Case("sleeper", "leagues.scoring_settings", {"league_id": "289646328504385536"}),
        Case("govuk-search", "pages.rank", {"query": "universal credit", "count": 3}),
        Case("odh-stays", "operating_seasons.search", {"limit": 5}),
        Case("odh-stays", "accommodations.detail", {"accommodation_id": "E93170F2FFF8459DEA805D5B7E696DA1"}),
        Case("odh-stays", "accommodations.search", {"query": "Bolzano", "limit": 3}),
        Case("listed-homes", "housing-lotteries.search", {"status": "Active", "limit": 3}),
        Case("listed-homes", "reo.search", {"state": "TX", "city": "Houston", "limit": 2}),
        Case("epo-patents", "patents.by_applicant", {"applicant": "Beheermaatschappij De Boer Nijmegen B.V.", "page": 1}),
        Case("epo-patents", "patents.get", {"publication": "EP 1000000 B1"}),
        Case("version-docs", "python.resolve", {"version": "3.12", "module": "json"}),
        Case("version-docs", "readthedocs.versions", {"project": "requests", "limit": 3}),
        Case("version-docs", "readthedocs.resolve", {"project": "requests", "version": "2.9.1"}),
        Case("steam-reviews", "reviews.app", {"app_id": 620, "limit": 3}),
        Case("bluesky", "profiles.get", {"actor": "did:plc:d4c7w7xvtklwi2mq22xbgny5"}),
        Case("bluesky", "profiles.search", {"query": "indie game developer", "limit": 5}),
        Case(
            "eurostat",
            "unemployment.monthly",
            {"geo": "DE", "start": "2023-01", "end": "2023-03"},
        ),
        Case(
            "business-licenses", "contractors.washington",
            {"query": "A & J Electric", "license_type": "EC", "limit": 2},
        ),
        Case("fdic-banks", "deposits.branches", {"state": "MT", "year": 2024, "limit": 3}),
        Case("census-boundaries", "boundaries.get", {"geoid": "36061"}),
        Case("wa-bills", "bills.get", {"biennium": "2025-26", "bill_number": 1217}),
        Case(
            "wa-bills", "bills.history",
            {"biennium": "2025-26", "bill_number": 1217, "bill_id": "EHB 1217", "limit": 3},
        ),
        Case("fec-committees", "totals.search", {"committee_id": "C00004275", "cycle": 2024}),
        Case("us-reports", "cases.search", {"volume": 347, "first_page": 483}),
        Case("us-reports", "cases.get", {"volume": 347, "case_file_id": "0483-01"}),
        Case(
            "musicbrainz", "releases.search",
            {"artist": "Radiohead", "album": "OK Computer", "country": "US", "limit": 3},
        ),
        Case(
            "musicbrainz", "releases.get", {"mbid": "6a09041b-0f79-3278-88d9-0552dd28d37f"},
        ),
        Case(
            "crossref",
            "articles.search",
            {"topic": "solar cell stability", "from_date": "2020", "until_date": "2022", "limit": 3},
        ),
        Case("crossref", "works.search", {"query": "retrieval augmented generation", "limit": 2}),
        Case("crossref", "works.get", resolve=resolve_crossref_work),
        Case("crossref", "journals.get", {"issn": "0028-0836"}),
        Case("crossref", "journals.works", {"issn": "0140-6736", "limit": 2}),
        Case("crossref", "works.updates", {"doi": "10.1016/S0140-6736(97)11096-0"}),
        Case("crossref", "works.references", {"doi": "10.1038/nature12373", "limit": 3}),
        Case("internetarchive", "captures.search", {"url": "example.com", "limit": 2}),
        Case(
            "wikidata",
            "sparql.query",
            {"query": "SELECT ?item ?itemLabel WHERE { ?item wdt:P31 wd:Q5; wdt:P19 wd:Q90; wdt:P106 wd:Q116; wdt:P569 ?dob. } LIMIT 1"},
        ),
        Case("hackernews", "feed.list", {"feed": "top", "limit": 2}),
        Case("hackernews", "items.get", resolve=resolve_hn_item),
        Case("hackernews", "users.get", resolve=resolve_hn_user),
        Case("hackernews", "search", {"query": "python", "limit": 2}),
        Case("pubmed", "articles.search", {"query": "asthma", "limit": 2}),
        Case("pubmed", "articles.get", resolve=resolve_pubmed_get),
        Case("europepmc", "articles.search", {"query": "asthma", "limit": 2}),
        Case("europepmc", "articles.get", resolve=resolve_europepmc_get),
        Case("arxiv", "papers.search", {"query": "all:electron", "limit": 2}),
        Case("arxiv", "papers.get", resolve=resolve_arxiv_get),
        Case("clinicaltrials", "studies.search", {"query": "asthma", "limit": 2}),
        Case("clinicaltrials", "studies.get", resolve=resolve_clinical_get),
        Case("openfda", "drug.labels.search", {"search": "aspirin", "limit": 1}),
        Case(
            "openfda",
            "recalls.search",
            {"category": "food", "state": "WI", "reported_from": "2026-01-01", "limit": 2},
        ),
        Case("openfda", "drug.ndc.search", {"search": "brand_name:aspirin", "limit": 1}),
        Case("openfda", "device.510k.search", {"search": "product_code:QFM", "limit": 1}),
        Case("federalregister", "documents.search", {"query": "broadband", "limit": 2}),
        Case("federalregister", "documents.get", resolve=resolve_federal_document),
        Case("federalregister", "agencies.list", {}),
        Case(
            "usaspending",
            "awards.search",
            {
                "naics_codes": ["561720"],
                "performed_in": [{"state": "TX"}],
                "new_awards_only": True,
                "start_date": "2026-01-01",
                "limit": 2,
            },
        ),
        Case("usaspending", "awards.get", resolve=resolve_usaspending_award),
        Case(
            "cms-hospitals", "hospitals.search",
            {"state": "OR", "min_beds": 301, "report_year": 2024, "limit": 3},
        ),
        Case("cms-hospitals", "access_agreements.search", {"about_interpreters": True, "limit": 3}),
        Case("epa-facilities", "greenchill_stores.search", {"state": "TX", "limit": 3}),
        Case("hotel-operators", "hotels.planned", {"limit": 3}),
        Case("npi", "providers.search", {"last_name": "Smith", "state": "CA", "limit": 2}),
        Case("npi", "providers.get", resolve=resolve_npi_get),
        Case("sec", "companies.get", {"identifier": "AAPL"}),
        Case("sec", "companies.revenue", {"identifier": "TGT", "years": 2}),
        Case("sec", "companies.search", {"query": "Apple", "limit": 5}),
        Case("sec", "companies.by_revenue", {
            "min_revenue_usd": 2_000_000_000, "max_revenue_usd": 3_000_000_000,
            "year": 2025, "limit": 5,
        }),
        Case("sec", "financials.concept", {
            "cik": "320193", "taxonomy": "us-gaap", "concept": "AccountsPayableCurrent",
            "unit": "USD", "form": "10-K", "limit": 5,
        }),
        Case("sec", "filings.history", {"identifier": "320193", "limit": 5}),
        Case("sec", "filings.search", {"identifier": "AAPL", "form": "10-K", "limit": 2}),
        Case("sec-form-d", "offerings.search", {"query": "Stripe", "limit": 5}),
        Case("sec-fulltext", "filings.search", {
            "query": "Snowflake", "forms": ["10-K"], "from_date": "2024-01-01",
            "to_date": "2024-12-31", "limit": 2,
        }),
        Case("sec-fulltext", "events.search", {
            "event": "executive_change", "from_date": "2026-12-01", "to_date": "2026-12-04",
            "limit": 2,
        }),
        Case("dbnomics", "observations.get", {"series_id": "LNS14000000", "month": "2023-11"}),
        Case("dbnomics", "observations.get", {"series_id": "CUUR0000SA0", "month": "2023-11"}),
        Case(
            "worldbank",
            "indicators.series",
            {"country": "US", "indicator": "SP.POP.TOTL", "per_page": 2},
        ),
        Case("worldbank", "countries.list", {"per_page": 2}),
        Case("worldbank", "indicators.list", {"per_page": 2}),
        Case("gleif", "lei-records.search", {"query": "Apple", "limit": 2}),
        Case("gleif", "lei-records.get", resolve=resolve_gleif_get),
        Case("gleif", "lei-records.parents", {"lei": "6354003LMZZAKOPXLX69"}),
        Case("google-trends-rss", "searches.trending", {"geo": "US", "limit": 5}),
        Case("adviews", "commercials.get", {"identifier": "dmbb01010"}),
        Case("adviews", "commercials.search", {"query": "Gillette", "limit": 3}),
        Case(
            "fr-recherche-entreprises",
            "companies.market",
            {"activity": "62.01Z", "department": "75", "limit": 3},
        ),
        Case(
            "contracts-finder",
            "notices.buyer_contacts",
            {"notice_id": "f11f9007-0e9c-424d-91b8-8a0dad751d1d"},
        ),
        Case("fleet-sales", "equipment-sales.search", {"make": "FORD", "model": "F150", "limit": 3}),
        Case("employer-pages", "jobs.list", {"employer": "my-guy-hvac"}),
        Case("employer-pages", "jobs.list", {"employer": "ds-air-heating"}),
        Case("employer-pages", "jobs.list", {"employer": "mr-duct"}),
        Case("employer-pages", "hiring.notice", {"site": "ralphs-heating"}),
        Case("greenhouse", "jobs.list", {"board_token": "stripe"}),
        Case("greenhouse", "jobs.get", resolve=resolve_greenhouse_get),
        Case("lever", "postings.list", {"site": "leverdemo", "limit": 2}),
        Case("lever", "postings.get", resolve=resolve_lever_get),
        Case("ashby", "board.get", {"board_name": "ashby"}),
        Case("smartrecruiters", "postings.list", {"company": "smartrecruiters", "limit": 2}),
        Case("smartrecruiters", "postings.get", resolve=resolve_smartrecruiters_get),
        Case("workable", "jobs.list", {"account": "busright"}),
        Case("workable", "jobs.get", resolve=resolve_workable_get),
        Case(
            "workday",
            "jobs.search",
            {
                "tenant": "nvidia",
                "wd": 5,
                "site": "NVIDIAExternalCareerSite",
                "search_text": "engineer",
                "limit": 2,
            },
        ),
        Case("workday", "jobs.get", resolve=resolve_workday_get),
        Case("breezy", "jobs.list", {"company": "matroid"}),
        Case("pinpoint", "jobs.list", {"tenant": "portnox"}),
        Case("pinpoint", "jobs.get", resolve=resolve_pinpoint_get),
        Case("bamboohr", "jobs.list", {"company": "zendesk"}),
        Case("bamboohr", "jobs.get", resolve=resolve_bamboohr_get),
        Case("wordpress", "posts.search", {"site": "a4m", "per_page": 2}),
        Case("wordpress", "posts.get", resolve=resolve_wordpress_post),
        Case("wordpress", "pages.search", {"site": "a4m", "per_page": 2}),
        Case("wordpress", "pages.get", resolve=resolve_wordpress_page),
        Case("wordpress", "terms.list", {"site": "a4m", "taxonomy": "categories", "per_page": 2}),
        Case("wikipedia", "pages.search", {"query": "Ada Lovelace", "limit": 2}),
        Case("wikipedia", "pages.get", resolve=resolve_wikipedia_page),
        Case("wikidata", "entities.search", {"query": "Ada Lovelace", "limit": 2}),
        Case("wikidata", "entities.get", resolve=resolve_wikidata_entity),
        Case(
            "socrata", "records.query", {"site": "chicago", "dataset_id": "ydr8-5enu", "limit": 2}
        ),
        Case("socrata", "datasets.search", {"site": "chicago", "query": "permits", "limit": 2}),
        Case("ckan", "packages.search", {"site": "sanjose", "query": "permits", "rows": 2}),
        Case("ckan", "packages.get", resolve=resolve_ckan_package),
        Case("ckan", "datastore.search", resolve=resolve_ckan_datastore),
        Case("openfoodfacts", "products.get", {"barcode": "3017620422003"}),
        Case("openfoodfacts", "products.search", {"query": "nutella", "page_size": 2}),
        Case("gbif", "species.search", {"query": "Quercus", "limit": 2}),
        Case("gbif", "species.get", resolve=resolve_gbif_species),
        Case("gbif", "occurrences.search", {"taxon_key": 2435099, "limit": 2}),
        Case("gbif", "occurrences.get", resolve=resolve_gbif_occurrence),
        Case(
            "openmeteo",
            "forecast.get",
            {"latitude": 39.7392, "longitude": -104.9847, "forecast_days": 1},
        ),
        Case("openmeteo", "geocoding.search", {"name": "Denver", "count": 2}),
        Case(
            "opentopodata",
            "elevation.get",
            {"dataset": "srtm90m", "locations": [[39.7392, -104.9847]]},
        ),
        Case("datacite", "dois.search", {"query": "climate", "page_size": 2}),
        Case("datacite", "dois.get", resolve=resolve_datacite_get),
        Case("zenodo", "records.search", {"query": "climate", "size": 2}),
        Case("zenodo", "records.get", resolve=resolve_zenodo_get),
        Case("uniprot", "proteins.search", {"query": "gene:BRCA2", "size": 2}),
        Case("uniprot", "proteins.get", resolve=resolve_uniprot_get),
        Case("alphafold", "predictions.get", {"qualifier": "P21359"}),
        Case("chembl", "molecules.search", {"query": "aspirin", "limit": 2}),
        Case("chembl", "molecules.get", resolve=resolve_chembl_get),
        Case("pubchem", "compounds.search", {"name": "aspirin", "limit": 2}),
        Case("pubchem", "compounds.get", {"cid": 2244}),
        Case("openbrewerydb", "breweries.search", {"query": "ale", "limit": 2}),
        Case("openbrewerydb", "breweries.get", resolve=resolve_brewery_get),
        Case("pokeapi", "pokemon.get", {"name": "pikachu"}),
        Case("pokeapi", "types.get", {"name": "electric"}),
        Case("datamuse", "words.meanings", {"word": "ocean", "limit": 2}),
        Case("datamuse", "words.rhymes", {"word": "ocean", "limit": 2}),
        Case("datamuse", "words.suggestions", {"prefix": "oce", "limit": 2}),
        Case("dictionaryapi", "entries.get", {"word": "hello"}),
        Case("nobelprize", "laureates.search", {"name": "curie", "limit": 2}),
        Case("nobelprize", "prizes.search", {"year": 2020, "limit": 2}),
        Case("spaceflightnews", "articles.search", {"query": "space", "limit": 2}),
        Case("spaceflightnews", "blogs.search", {"query": "space", "limit": 2}),
        Case("launchlibrary", "launches.upcoming", {"limit": 2}),
        Case("launchlibrary", "events.upcoming", {"limit": 2}),
        Case("wheretheiss", "satellites.get", {"id": 25544}),
        Case("wheretheiss", "positions.list", {"id": 25544, "timestamps": [int(time.time())]}),
        Case("gutendex", "books.search", {"query": "dickens"}),
        Case("openverse", "audio.search", {"query": "birds", "page_size": 2}),
        Case(
            "openverse",
            "images.search",
            {"query": "redwood forest", "category": "photograph", "license": "by", "page_size": 2},
        ),
        Case("stackexchange", "questions.search", {"limit": 2}),
        Case("github", "repos.get", {"owner": "python", "repo": "cpython"}),
        Case("github", "releases.latest", {"owner": "astral-sh", "repo": "uv"}),
        Case("github", "users.get", {"username": "torvalds"}),
        Case("npmjs", "packages.get", {"package": "react"}),
        Case("npmjs", "packages.search", {"query": "react", "limit": 2}),
        Case("pypi", "packages.get", {"project": "requests"}),
        Case("pypi", "releases.get", {"project": "uv", "version": "0.13.15"}),
        Case("feeds", "pypi.releases", {"project": "uv", "limit": 3}),
        Case("crates", "crates.search", {"query": "serde", "limit": 2}),
        Case("crates", "crates.get", {"crate": "serde"}),
        Case("maven", "artifacts.search", {"query": "guava", "limit": 2}),
        Case("nuget", "packages.search", {"query": "newtonsoft", "limit": 2}),
        Case("packagist", "packages.search", {"query": "monolog", "limit": 2}),
        Case("rubygems", "gems.search", {"query": "rails"}),
        Case("nasaimages", "media.search", {"query": "apollo"}),
        Case(
            "usgs",
            "earthquakes.search",
            {"start_time": "2024-01-01", "end_time": "2024-01-02", "limit": 2},
        ),
        Case("nws", "alerts.active", {}),
        Case("nagerdate", "holidays.list", {"year": 2026, "country": "US"}),
        Case("nagerdate", "countries.list", {}),
        Case("orcid", "people.get", {"orcid": "0000-0002-1825-0097"}),
        Case("dockerhub", "repositories.search", {"query": "nginx", "limit": 2}),
        Case("dockerhub", "tags.list", {"namespace": "library", "repository": "nginx", "limit": 2}),
        Case("endoflife", "products.get", {"product": "python"}),
        Case("osv", "vulnerabilities.get", {"id": "CVE-2021-44228"}),
        Case(
            "osv",
            "vulnerabilities.query",
            {"package": "jinja2", "ecosystem": "PyPI", "version": "3.1.2"},
        ),
        Case("cisa", "kev.list", {}),
        Case("firstepss", "scores.get", {"cve": "CVE-2021-44228"}),
        Case("devto", "articles.search", {"tag": "python", "limit": 2}),
        Case("devto", "articles.get", resolve=resolve_devto_get),
        Case("inaturalist", "taxa.search", {"query": "Quercus", "limit": 2}),
        Case("inaturalist", "observations.search", resolve=resolve_inaturalist_observations),
        Case("harvarddataverse", "datasets.search", {"query": "climate", "limit": 2}),
        Case("feeds", "feeds.list", {}),
        Case("feeds", "feed.read", {"feed": "mit-news", "limit": 2}),
        Case("feeds", "feed.read", {"feed": "nhpr", "limit": 2}),
        Case("feeds", "feed.read", {"feed": "bank-of-canada", "limit": 2}),
        Case("oai", "repository.identify", {"site": "oapen"}),
        Case("oai", "records.list", {"site": "oapen", "limit": 2}),
        Case("oai", "records.get", resolve=resolve_oai_record),
        Case(
            "stac",
            "collections.list",
            {"site": "planetarycomputer-microsoft-com-api-stac-v1", "limit": 2},
        ),
        Case(
            "stac",
            "collections.get",
            {
                "site": "planetarycomputer-microsoft-com-api-stac-v1",
                "collection_id": "sentinel-2-l2a",
            },
        ),
        Case("texas-tdlr-licenses", "licenses.search", {"license_type": "AIRREF", "name": "Carrier", "limit": 2}),
        Case("texas-comptroller-franchise-tax", "account_status.search", {"name": "Tesla", "limit": 2}),
        Case("fmcsa-safer", "carriers.get", {"query": "264184", "kind": "USDOT"}),
        Case("consolidated-screening-list", "entities.search", {"query": "Supachoke", "limit": 2}),
        Case("fema-nfhl", "flood_zones.lookup", {"latitude": 25.7617, "longitude": -80.1918}),
        Case("noaa-storm-events", "events.search", {"year": 2025, "state": "Georgia", "event_type": "Thunderstorm Wind", "limit": 2}),
        Case("yellowpages", "businesses.search", {"query": "coffee", "location": "Austin, TX", "limit": 2}),
        Case("yellowpages", "profiles.get", {"url": "https://www.yellowpages.com/austin-tx/mip/summer-moon-coffee-south-1st-9992223"}),
        Case("bbb", "businesses.search", {"query": "coffee", "location": "Austin, TX", "limit": 2}),
        Case("bbb", "profiles.get", {"url": "https://www.bbb.org/us/tx/austin/profile/coffee-and-tea/ryze-inc-0825-1000235729"}),
        Case("allbiz", "businesses.search", {"query": "Magnetic Ticket", "location": "Dallas, TX", "limit": 2}),
        Case("allbiz", "profiles.get", {"url": "https://www.allbiz.com/business/magnetic-ticket-label-corporation_1i-214-634-8600"}),
        Case("iapd", "firms.search", {"query": "Edward Jones", "limit": 2}),
        Case("iapd", "individuals.search", {"query": "Ronald Smith", "limit": 2}),
        Case("digitalnz", "records.search", {"query": "climate", "limit": 2}),
        Case("arcgis", "catalog.search", {"query": "wildfire", "limit": 2}),
        Case(
            "arcgis",
            "layers.query",
            {
                "service_url": "https://services9.arcgis.com/RHVPKKiFTONKtxq3/arcgis/rest/services/USA_Wildfires_v1/FeatureServer",
                "layer_id": 0,
                "limit": 2,
            },
        ),
        Case("osha-violations", "inspections.search", {"company_name": "Tyson", "limit": 2}),
        Case("food-plant-inspections", "establishments.search", {"state": "NE", "limit": 2}),
        Case("sec-form-adv", "advisers.search", {"company_name": "Blackstone", "limit": 2}),
        Case("warn-notices", "layoffs.search", {"state": "TX", "limit": 2}),
        Case(
            "cms-hospital-affiliations",
            "affiliations.search",
            {"facility_ccn": "360180", "limit": 2},
        ),
        Case(
            "sec-revenue-screens",
            "companies.search",
            {"min_revenue": 2_000_000_000, "year": 2024, "limit": 2},
        ),
        Case("uscg-vessels", "vessels.search", {"vessel_name": "HORNBLOWER", "limit": 2}),
        Case("state-ucc-liens", "filings.search", {"state": "CO", "secured_party": "Kubota", "limit": 2}),
        Case("asbestos-contractors", "contractors.search", {"state": "CA", "limit": 2}),
        Case(
            "us-power-plants",
            "plants.search",
            {"state": "TX", "fuel_source": "nuclear", "limit": 2},
        ),
        Case(
            "city-demolition-permits",
            "permits.search",
            {"jurisdiction": "chicago", "limit": 2},
        ),
        Case(
            "public-procurement-bids",
            "bids.search",
            {"jurisdiction": "new-york-city", "limit": 2},
        ),
    ]


async def _expected_keyless_capabilities(
    excluded: set[tuple[str, str]],
) -> set[tuple[str, str]]:
    app = create_app(Settings())
    try:
        return {
            (adapter.provider_id, capability.id)
            for adapter in app.state.registry.all()
            for capability in adapter.descriptor.capabilities
            if (adapter.provider_id, capability.id) not in excluded
        }
    finally:
        await app.state.http.close()
        await app.state.cache.close()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_for_health(client: httpx.AsyncClient, url: str) -> None:
    for _ in range(120):
        try:
            response = await client.get(url)
            if response.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.25)
    raise RuntimeError("Server did not become healthy")


async def run() -> int:
    if not Settings().contact_email:
        raise SystemExit("Set PERGAMON_CONTACT_EMAIL for the SEC checks.")
    auth_blocked: dict[tuple[str, str], str] = {}
    extra_cases: list[Case] = []
    auth_env: dict[str, str] = {}
    for (provider, capability), spec in AUTH_CASES.items():
        env_name = str(spec["env"])
        options = dict(spec["options"])
        credential = os.environ.get(env_name) or spec.get("demo")
        if credential:
            auth_env[env_name] = str(credential)
            extra_cases.append(Case(provider, capability, options))
        else:
            auth_blocked[(provider, capability)] = env_name
    live_cases = cases() + extra_cases
    covered = {(case.provider, case.capability) for case in live_cases}
    expected = await _expected_keyless_capabilities(set(auth_blocked))
    missing = sorted(expected - covered)
    extra = sorted(covered - expected)
    if missing or extra:
        print("CASE COVERAGE ERROR", {"missing": missing, "extra": extra})
        return 2

    port = _free_port()
    log_dir = Path(".live")
    log_dir.mkdir(exist_ok=True)  # noqa: ASYNC240
    log_file = (log_dir / "uvicorn.log").open("w")  # noqa: ASYNC240
    env = os.environ.copy()
    env.update(
        {
            "PERGAMON_REDIS_URL": "",
            "PERGAMON_REQUEST_TIMEOUT_SECONDS": "60",
            "PERGAMON_MAX_RESPONSE_BYTES": "10000000",
            "PERGAMON_MIN_HOST_INTERVAL_SECONDS": "0.11",
            "PERGAMON_DEFAULT_CACHE_TTL_SECONDS": "300",
            **auth_env,
        }
    )
    process = subprocess.Popen(  # noqa: ASYNC220
        [
            sys.executable,
            "-m",
            "uvicorn",
            "pergamon.app:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        env=env,
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    checkpoint = log_dir / f"cases-{time.time_ns()}.jsonl"
    print(f"Per-case results: {checkpoint}", flush=True)
    results: list[dict[str, JsonValue]] = []
    failures: list[str] = []
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=300) as client:
            await _wait_for_health(client, "/healthz")
            ctx = LiveContext(client)
            for index, case in enumerate(live_cases, start=1):
                options = case.options
                if case.resolve is not None:
                    try:
                        options = await case.resolve(ctx)
                    except Exception as exc:
                        message = f"{case.provider}/{case.capability}: resolver failed: {exc}"
                        print(f"FAIL {index:3}/{len(live_cases)} {message}")
                        failures.append(message)
                        results.append(
                            {
                                "provider": case.provider,
                                "capability": case.capability,
                                "status": "resolver_failed",
                                "error": str(exc),
                            }
                        )
                        await asyncio.to_thread(save_case, checkpoint, results[-1])
                        continue
                attempts = 0
                start = time.monotonic()
                while True:
                    attempts += 1
                    try:
                        body = await ctx.call(case.provider, case.capability, options)
                        elapsed = round((time.monotonic() - start) * 1000)
                        primitives = body.get("primitives") if isinstance(body, dict) else []
                        kinds = sorted(
                            {str(item.get("kind")) for item in primitives if isinstance(item, dict)}
                        )
                        full_bytes, compact_bytes = ctx.sizes[json.dumps(
                            {"provider": case.provider, "capability": case.capability,
                             "options": options}, sort_keys=True, separators=(",", ":"))]
                        results.append(
                            {
                                "provider": case.provider,
                                "capability": case.capability,
                                "status": "passed",
                                "plan_and_compact": True,
                                "first_record_id": primitives[0]["id"],
                                "raw_bytes": full_bytes,
                                "first_three_bytes": compact_bytes,
                                "attempts": attempts,
                                "latency_ms": elapsed,
                                "primitives": len(primitives),
                                "kinds": kinds,
                                "source_urls": body["provenance"]["source_urls"],
                            }
                        )
                        print(
                            f"PASS {index:3}/{len(live_cases)} {case.provider:18} "
                            f"{case.capability:28} {elapsed:6}ms primitives={len(primitives)}"
                        )
                        break
                    except Exception as exc:
                        if isinstance(exc, (AssertionError, RateLimited)) or attempts >= 3:
                            elapsed = round((time.monotonic() - start) * 1000)
                            message = f"{case.provider}/{case.capability}: {exc}"
                            print(f"FAIL {index:3}/{len(live_cases)} {message}")
                            failures.append(message)
                            results.append(
                                {
                                    "provider": case.provider,
                                    "capability": case.capability,
                                    "status": "failed",
                                    "attempts": attempts,
                                    "latency_ms": elapsed,
                                    "error": str(exc),
                                }
                            )
                            break
                        await asyncio.sleep(attempts)
                await asyncio.to_thread(save_case, checkpoint, results[-1])

            # Real cache behavior through the live server.
            probe_options = {"query": f"cache-probe-{time.time_ns()}", "limit": 1}
            first = await client.post(
                "/v1/scrape",
                json={
                    "provider": "crossref",
                    "capability": "works.search",
                    "options": probe_options,
                },
            )
            second = await client.post(
                "/v1/scrape",
                json={
                    "provider": "crossref",
                    "capability": "works.search",
                    "options": probe_options,
                },
            )
            first_body = first.json()
            second_body = second.json()
            assert first_body["provenance"]["cache_hit"] is False
            assert second_body["provenance"]["cache_hit"] is True
            assert first_body["data"] == second_body["data"]
            results.append(
                {
                    "provider": "crossref",
                    "capability": "cache.probe",
                    "status": "passed",
                    "first_cache_hit": False,
                    "second_cache_hit": True,
                }
            )

            # Real batch behavior through the live server.
            batch = await client.post(
                "/v1/batch",
                json={
                    "calls": [
                        {
                            "provider": "crossref",
                            "capability": "works.search",
                            "options": {"query": "batch-probe", "limit": 1},
                        },
                        {
                            "provider": "openbrewerydb",
                            "capability": "breweries.search",
                            "options": {"query": "ale", "limit": 1},
                        },
                        {
                            "provider": "not-a-provider",
                            "capability": "x",
                            "options": {},
                        },
                    ]
                },
            )
            batch_body = batch.json()
            assert [item["index"] for item in batch_body["items"]] == [0, 1, 2]
            assert batch_body["items"][0]["success"] is True
            assert batch_body["items"][1]["success"] is True
            assert batch_body["items"][2]["error"]["code"] == "provider_not_found"
            results.append(
                {
                    "provider": "gateway",
                    "capability": "batch.probe",
                    "status": "passed",
                    "successes": 2,
                    "expected_errors": 1,
                }
            )

            # Auth boundary: real calls, no credentials configured.
            for (provider, capability), env_name in auth_blocked.items():
                options = dict(AUTH_CASES[(provider, capability)]["options"])
                response = await client.post(
                    "/v1/scrape",
                    json={"provider": provider, "capability": capability, "options": options},
                )
                body = response.json()
                assert response.status_code == 503
                assert body["error"]["code"] == "provider_not_configured"
                assert env_name in body["error"]["message"]
                results.append(
                    {
                        "provider": provider,
                        "capability": capability,
                        "status": "auth_blocked",
                        "required_env": env_name,
                    }
                )
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
        log_file.close()

    # Real MCP stdio process, not an in-process mock.
    mcp_result: dict[str, JsonValue] = {}
    async with stdio_client(
        StdioServerParameters(command=sys.executable, args=["-m", "pergamon.mcp_server"])
    ) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            tool_names = sorted(tool.name for tool in tools.tools)
            discovery = await session.call_tool("discover", {"query": "crossref", "limit": 3})
            discovery_payload = json.loads(discovery.content[0].text)
            batch = await session.call_tool(
                "execute_batch",
                {
                    "calls": [
                        {
                            "provider": "crossref",
                            "capability": "works.search",
                            "options": {"query": "mcp-probe", "limit": 1},
                        },
                        {
                            "provider": "openbrewerydb",
                            "capability": "breweries.search",
                            "options": {"query": "ale", "limit": 1},
                        },
                    ]
                },
            )
            batch_payload = json.loads(batch.content[0].text)
            assert len(tool_names) == 13 and {"plan", "research", "read_records"} <= set(tool_names)
            assert discovery_payload["providers"]
            assert all(item["success"] for item in batch_payload["items"])
            mcp_result = {
                "tools": tool_names,
                "discovery_providers": [
                    provider["id"] for provider in discovery_payload["providers"]
                ],
                "batch_successes": len(batch_payload["items"]),
            }
    results.append({"provider": "mcp", "capability": "stdio", "status": "passed", **mcp_result})

    output = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "server": f"http://127.0.0.1:{port}",
        "keyless_cases": len(live_cases),
        "passed": sum(1 for item in results if item["status"] == "passed"),
        "failed": len(failures),
        "auth_blocked": len(auth_blocked),
        "mcp": mcp_result,
        "results": results,
    }
    Path("docs/live-verification.json").write_text(  # noqa: ASYNC240
        json.dumps(output, indent=2, ensure_ascii=False) + "\n"
    )
    print(
        json.dumps(
            {
                "keyless_cases": len(live_cases),
                "passed": output["passed"],
                "failed": output["failed"],
                "auth_blocked": output["auth_blocked"],
                "mcp_tools": len(mcp_result.get("tools", [])),
            },
            indent=2,
        )
    )
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run()))
