from __future__ import annotations

import json
from collections import Counter
from importlib import resources
from typing import Literal

from pydantic import BaseModel, JsonValue

from pergamon.alternatives import Alternative, alternative
from pergamon.errors import ProviderNotFound

CatalogStatus = Literal[
    "available",
    "configurable",
    "planned",
    "paid_excluded",
    "non_data",
]

# Maps a catalog slug to the provider id that can execute it now.
DIRECT_CATALOG_PROVIDERS: dict[str, str] = {
    "biorxiv-org": "biorxiv",
    "firecrawl-biorxiv-medrxiv": "biorxiv",
    "chess-com": "chess",
    "api-exchange-coinbase-com": "coinbase-exchange",
    "contractsfinder-service-gov-uk": "contracts-finder",
    "defillama-com": "defillama",
    "finra-org": "finra-brokercheck",
    "nhtsa-gov": "nhtsa",
    "vpic-nhtsa-dot-gov": "nhtsa",
    "reporter-nih-gov": "nih-reporter",
    "openligadb-de": "openliga",
    "openrouter-ai": "openrouter",
    "comtradeplus-un-org": "comtrade",
    "data-boston-gov": "portal-data-boston-gov",
    "data-cincinnati-oh-gov": "portal-data-cincinnati-oh-gov",
    "data-edmonton-ca": "portal-data-edmonton-ca",
    "data-nola-gov": "portal-data-nola-gov",
    "data-sanantonio-gov": "portal-data-sanantonio-gov",
    "data-colorado-gov": "portal-data-colorado-gov",
    "cvm-gov-br": "portal-dados-cvm-gov-br",
    "data-brla-gov": "portal-data-brla-gov",
    "juntadeandalucia-es": "portal-www-juntadeandalucia-es",
    "data-lacity-org": "portal-data-lacity-org",
    "data-montgomerycountymd-gov": "portal-data-montgomerycountymd-gov",
    "data-nj-gov": "portal-data-nj-gov",
    "data-cityofnewyork-us": "portal-data-cityofnewyork-us",
    "open-alberta-ca": "portal-open-alberta-ca",
    "data-gov-lv": "portal-data-gov-lv",
    "data-wprdc-org": "portal-data-wprdc-org",
    "api-tidesandcurrents-noaa-gov": "noaa-coops",
    "archive-org": "internetarchive",
    "banks-data-fdic-gov": "fdic-banks",
    "bls-gov": "bls",
    "clevelandart-org": "clevelandart",
    "firecrawl-irs-nonprofits": "propublica-nonprofits",
    "firecrawl-norway-brreg": "brreg-enhetsregisteret",
    "fiscaldata-treasury-gov": "treasury-fiscaldata",
    "frankfurter-dev": "frankfurter",
    "huggingface-co": "huggingface",
    "ntrs-nasa-gov": "nasa-ntrs",
    "openreview-net": "openreview",
    "photon-komoot-io": "photon",
    "recherche-entreprises-api-gouv-fr": "fr-recherche-entreprises",
    "ted-europa-eu": "ted",
    "zippopotam-us": "zippopotam",
    "crossref": "crossref",
    "crossref-org": "crossref",
    "news-ycombinator-com": "hackernews",
    "pubmed-ncbi-nlm-nih-gov": "pubmed",
    "europepmc-org": "europepmc",
    "arxiv-org": "arxiv",
    "clinicaltrials-gov": "clinicaltrials",
    "firecrawl-clinical-trials": "clinicaltrials",
    "firecrawl-fda-drug-labels": "openfda",
    "firecrawl-fda-recalls": "openfda",
    "federalregister-gov": "federalregister",
    "usaspending-gov": "usaspending",
    "firecrawl-usaspending": "usaspending",
    "npiregistry-cms-hhs-gov": "npi",
    "sec-gov": "sec",
    "firecrawl-sec-filers": "sec",
    "data-worldbank-org": "worldbank",
    "gleif-org": "gleif",
    "firecrawl-gleif": "gleif",
    "greenhouse-io": "greenhouse",
    "breezy-hr": "breezy",
    "nager-at": "nagerdate",
    "orcid-org": "orcid",
    "hub-docker-com": "dockerhub",
    "endoflife-date": "endoflife",
    "osv-dev": "osv",
    "cisa-gov": "cisa",
    "first-org": "firstepss",
    "dev-to": "devto",
    "inaturalist-org": "inaturalist",
    "dataverse-harvard-edu": "harvarddataverse",
    "national-park-service": "nps",
    "regulations-gov": "regulations",
    "pinpointhq-com": "pinpoint",
    "bamboohr-com": "bamboohr",
    "lever-co": "lever",
    "ashbyhq-com": "ashby",
    "smartrecruiters-com": "smartrecruiters",
    "workable": "workable",
    "myworkdayjobs-com": "workday",
    "wikipedia": "wikipedia",
    "wikidata-org": "wikidata",
    "openfoodfacts-org": "openfoodfacts",
    "world-openfoodfacts-org": "openfoodfacts",
    "gbif-org": "gbif",
    "open-meteo-com": "openmeteo",
    "api-opentopodata-org": "opentopodata",
    "datacite-org": "datacite",
    "zenodo-org": "zenodo",
    "uniprot-org": "uniprot",
    "firecrawl-uniprot-proteins": "uniprot",
    "alphafold-ebi-ac-uk": "alphafold",
    "ebi-ac-uk-chembl": "chembl",
    "pubchem-ncbi-nlm-nih-gov": "pubchem",
    "openbrewerydb-org": "openbrewerydb",
    "pokeapi-co": "pokeapi",
    "datamuse-com": "datamuse",
    "dictionaryapi-dev": "dictionaryapi",
    "nobelprize-org": "nobelprize",
    "api-spaceflightnewsapi-net": "spaceflightnews",
    "ll-thespacedevs-com": "launchlibrary",
    "api-wheretheiss-at": "wheretheiss",
    "gutenberg-gutendex-com": "gutendex",
    "openverse-org": "openverse",
    "stackexchange-com": "stackexchange",
    "github-com": "github",
    "firecrawl-github-releases": "github",
    "npmjs-com": "npmjs",
    "pypi-org": "pypi",
    "crates-io": "crates",
    "central-sonatype-com": "maven",
    "nuget-org": "nuget",
    "packagist-org": "packagist",
    "rubygems-org": "rubygems",
    "firecrawl-openstates": "openstates",
    "courtlistener-com": "courtlistener",
    "images-nasa-gov": "nasaimages",
    "earthquake-usgs-gov": "usgs",
    "api-weather-gov": "nws",
    "mit-edu": "feeds",
    "nhpr-org": "feeds",
    "bankofcanada-ca": "feeds",
    "oapen-org": "oai",
    "arcgis-com": "arcgis",
    "a4m-com": "wordpress",
    "absoluterentals-com": "wordpress",
    "data-cityofchicago-org": "socrata",
    "data-sanjoseca-gov": "ckan",
}

CONFIGURABLE_FAMILIES: dict[str, str] = {
    "wordpress_rest": "wordpress",
    "socrata": "socrata",
    "ckan": "ckan",
    "arcgis_rest": "arcgis",
    "rss_atom": "feeds",
    "oai_pmh": "oai",
}


class CatalogEntry(BaseModel):
    slug: str
    name: str
    category: str
    status: CatalogStatus
    provider_id: str | None = None
    source_family: str
    upstream: str
    recipe: str
    license_class: str
    license_note: str
    url: str
    guide_url: str | None
    description: str
    alternative: Alternative | None = None


class CatalogResponse(BaseModel):
    entries: list[CatalogEntry]
    total: int
    limit: int
    offset: int
    status_counts: dict[str, int]


class Catalog:
    def __init__(self, entries: list[CatalogEntry]) -> None:
        self._entries = entries
        self._by_slug = {entry.slug: entry for entry in entries}
        self._status_counts = Counter(entry.status for entry in entries)

    @classmethod
    def load(cls) -> Catalog:
        resource = resources.files("pergamon.data").joinpath("provider_catalog.json")
        raw = json.loads(resource.read_text(encoding="utf-8"))
        entries = [cls._entry(item) for item in raw]
        return cls(entries)

    @staticmethod
    def _entry(raw: dict[str, JsonValue]) -> CatalogEntry:
        slug = str(raw.get("slug") or "")
        access = str(raw.get("access") or "")
        family = str(raw.get("source_family") or "source_discovery")
        if slug in DIRECT_CATALOG_PROVIDERS:
            status: CatalogStatus = "available"
            provider_id = DIRECT_CATALOG_PROVIDERS[slug]
        elif access == "skip_paid":
            status = "paid_excluded"
            provider_id = None
        elif access == "skip_non_data":
            status = "non_data"
            provider_id = None
        elif family in CONFIGURABLE_FAMILIES:
            status = "configurable"
            provider_id = CONFIGURABLE_FAMILIES[family]
        else:
            status = "planned"
            provider_id = None
        return CatalogEntry(
            slug=slug,
            alternative=alternative(slug) if status == "paid_excluded" else None,
            name=str(raw.get("name") or slug),
            category=str(raw.get("directory_category") or "Other"),
            status=status,
            provider_id=provider_id,
            source_family=family,
            upstream=str(raw.get("upstream") or ""),
            recipe=str(raw.get("free_endpoint_recipe") or ""),
            license_class=str(raw.get("license_class") or ""),
            license_note=str(raw.get("license_and_access_note") or ""),
            url=str(raw.get("url") or ""),
            guide_url=str(raw.get("guide_url")) if raw.get("guide_url") else None,
            description=str(raw.get("description") or ""),
        )

    def get(self, slug: str) -> CatalogEntry:
        try:
            return self._by_slug[slug]
        except KeyError as exc:
            raise ProviderNotFound(f"Unknown catalog entry: {slug}") from exc

    def search(
        self,
        *,
        query: str | None = None,
        status: CatalogStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> CatalogResponse:
        entries = self._entries
        if status is not None:
            entries = [entry for entry in entries if entry.status == status]
        if query:
            needle = query.casefold()
            scored: list[tuple[int, CatalogEntry]] = []
            for entry in entries:
                name = entry.name.casefold()
                slug = entry.slug.casefold()
                category = entry.category.casefold()
                description = entry.description.casefold()
                if name.startswith(needle):
                    score = 0
                elif needle in name:
                    score = 1
                elif slug.startswith(needle):
                    score = 2
                elif needle in slug:
                    score = 3
                elif needle in category:
                    score = 4
                elif needle in description:
                    score = 5
                else:
                    continue
                scored.append((score, entry))
            scored.sort(key=lambda item: (item[0], item[1].name.casefold()))
            entries = [entry for _, entry in scored]
        else:
            entries = sorted(entries, key=lambda entry: entry.name.casefold())
        total = len(entries)
        page = entries[offset : offset + limit]
        return CatalogResponse(
            entries=page,
            total=total,
            limit=limit,
            offset=offset,
            status_counts=dict(self._status_counts),
        )
