"""Generate the public explorer from the shipped registry. Never load a user's .env."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from live_verify import AUTH_CASES, cases
from manifest_publication import (
    TASKS_OUTPUT,
    Publication,
    load_task_source,
    publish,
    render_tasks,
)
from pydantic import BaseModel, JsonValue

from pergamon.alternatives import EXTRA_NAMES, routes
from pergamon.catalog import Catalog
from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.manifest import load_manifests
from pergamon.operation_checks import OperationCheck, operation_check
from pergamon.providers.factory import build_adapters
from pergamon.providers.portals import publishers
from pergamon.registry import ProviderRegistry
from pergamon.workflows import list_workflows

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "docs/assets/providers.json"


class Operation(BaseModel):
    id: str
    summary: str
    required: list[str]
    optional: list[str]
    example: dict[str, JsonValue]
    check: OperationCheck | None = None


class Source(BaseModel):
    id: str
    name: str
    category: str
    website: str
    discovery_hosts: tuple[str, ...] | None = None
    license: str | None
    credit: str | None
    setting: str | None
    operations: list[Operation]


GROUPS = {
    "Business": "allbiz yellowpages bbb business-licenses brasilapi eu-vies finland-prh opencharities uk-findthatcharity finra-brokercheck cnac "
    "brreg-enhetsregisteret fr-recherche-entreprises gleif propublica-nonprofits "
    "ror sec openbrewerydb texas-tdlr-licenses texas-comptroller-franchise-tax fmcsa-safer consolidated-screening-list iapd",
    "Finance": "edgar-snapshot coinbase-exchange coingecko coinpaprika comtrade defillama eurostat kraken open-prices uk-land-registry "
    "bls dbnomics cfpb-complaints fdic-banks us-bank-charters frankfurter treasury-fiscaldata worldbank",
    "Government": "epo-patents brazil-camara canada-openparliament eu-parliament ireland-oireachtas scotland-parliament uk-parliament cpsc nhtsa "
    "courtlistener us-reports federalregister openstates wa-bills fec-committees regulations usaspending "
    "contracts-finder ted worldbank-procurement fleet-sales",
    "Jobs": "employer-pages ashby bamboohr breezy greenhouse jobicy lever pinpoint remoteok smartrecruiters "
    "workable workday",
    "Research": "biorxiv nih-reporter openaire opencitations osf osti plos "
    "arxiv crossref datacite doaj europepmc hal harvarddataverse nasa-ntrs "
    "nobelprize openalex openreview orcid pubmed zenodo",
    "Science & health": "openbeautyfacts who-gho "
    "alphafold chembl clinicaltrials gbif inaturalist npi cms-hospitals openfda "
    "openfoodfacts pubchem uniprot",
    "Places & nature": "census-boundaries odh-stays listed-homes adsb-lol aviationweather citybikes mbta tfl swiss-transport "
    "arcgis eonet nagerdate noaa-coops nps nws openmeteo opentopodata "
    "photon usgs usgs-water zippopotam fema-nfhl noaa-storm-events",
    "Culture": "sleeper steam-reviews chess deezer itunes jolpica-f1 mlb-stats musicbrainz nhl openliga radio-browser tvmaze digitalnz "
    "artic clevelandart datamuse dictionaryapi gutendex internetarchive loc "
    "nasaimages openlibrary openverse pokeapi wikidata wikipedia adviews",
    "Technology": "version-docs openrouter disposable-domains "
    "cisa crates dockerhub endoflife firstepss github huggingface maven npmjs "
    "nuget osv packagist pypi rubygems stackexchange",
    "Web & data": "govuk-search stac bluesky gdelt lemmy lobsters mastodon public-news tranco wikimedia-pageviews "
    "ckan devto feeds google-trends-rss hackernews launchlibrary oai socrata spaceflightnews "
    "wheretheiss wordpress",
}


def categories() -> dict[str, str]:
    """The explorer category of every provider that is listed by hand."""
    found = {name: group for group, names in GROUPS.items() for name in names.split()}
    found.update({pub.id: "Web & data" for pub in publishers()})
    return found


def publication() -> Publication:
    """Task cards, categories and examples of the manifests that publish themselves."""
    return publish(load_task_source(), load_manifests(), categories())


def examples() -> dict[tuple[str, str], dict[str, JsonValue]]:
    # Live tests resolve some IDs from earlier requests. A static guide needs concrete examples.
    data: dict[tuple[str, str], dict[str, JsonValue]] = {
        ("wheretheiss", "positions.list"): {"id": 25544, "timestamps": [1797031716]},
        ("crossref", "works.get"): {"doi": "10.1038/nature12373"},
        ("hackernews", "items.get"): {"id": 50857431},
        ("hackernews", "users.get"): {"username": "sfkgtbor"},
        ("pubmed", "articles.get"): {"pmid": "23903748"},
        ("europepmc", "articles.get"): {"source": "MED", "id": "23903748"},
        ("arxiv", "papers.get"): {"id": "cond-mat/0011267"},
        ("clinicaltrials", "studies.get"): {"nct_id": "NCT03441815"},
        ("federalregister", "documents.get"): {"document_number": "2026-16503"},
        ("usaspending", "awards.get"): {"award_id": "CONT_AWD_NNG07HW20C_8000_-NONE-_-NONE-"},
        ("npi", "providers.get"): {"number": "1104130236"},
        ("gleif", "lei-records.get"): {"lei": "254900YFHJQF7IGH6V15"},
        ("greenhouse", "jobs.get"): {"board_token": "stripe", "job_id": 8138044},
        ("lever", "postings.get"): {
            "site": "leverdemo",
            "posting_id": "ad208490-4052-4f91-a57e-433f2d1e484b",
        },
        ("smartrecruiters", "postings.get"): {
            "company": "smartrecruiters",
            "posting_id": "744000164793960",
        },
        ("workable", "jobs.get"): {"account": "busright", "shortcode": "2BF80B7E27"},
        ("workday", "jobs.get"): {
            "tenant": "nvidia",
            "wd": 5,
            "site": "NVIDIAExternalCareerSite",
            "path": "/job/US-CA-Santa-Clara/"
            "Senior-Software-Engineer--Agentic-Engineering_JR2018162",
        },
        ("bamboohr", "jobs.get"): {"company": "zendesk", "id": "15"},
        ("pinpoint", "jobs.get"): {"tenant": "portnox", "id": "550709"},
        ("wordpress", "posts.get"): {"site": "a4m", "id": 20565},
        ("wordpress", "pages.get"): {"site": "a4m", "id": 1137},
        ("wikipedia", "pages.get"): {"title": "Ada Lovelace"},
        ("wikidata", "entities.get"): {"id": "Q7259"},
        ("ckan", "packages.get"): {"site": "sanjose", "id": "fd9ceb0c-75e0-402e-9fe3-3f6e04f2c23f"},
        ("ckan", "datastore.search"): {
            "site": "sanjose",
            "resource_id": "761b7ae8-3be1-4ad6-923d-c7af6404a904",
            "limit": 2,
        },
        ("gbif", "species.get"): {"key": 335094696},
        ("gbif", "occurrences.get"): {"key": 5938145577},
        ("datacite", "dois.get"): {"doi": "10.5281/zenodo.25107763"},
        ("zenodo", "records.get"): {"id": 23077368},
        ("uniprot", "proteins.get"): {"accession": "A0A803T7B8"},
        ("chembl", "molecules.get"): {"chembl_id": "CHEMBL6329"},
        ("openbrewerydb", "breweries.get"): {"id": "13f19f47-cac4-44df-b4f3-728e4dcde6c5"},
        ("devto", "articles.get"): {"id": 5242159},
        ("inaturalist", "observations.search"): {"taxon_id": 47851, "limit": 2},
        ("oai", "records.get"): {
            "site": "oapen",
            "identifier": "oai:library.oapen.org:20.500.12657/60401",
        },
        ("stac", "collections.get"): {
            "site": "planetarycomputer-microsoft-com-api-stac-v1",
            "collection_id": "sentinel-2-l2a",
        },
    }
    for example in publication().examples:
        data[(example.provider, example.capability)] = example.options
    for case in cases():
        if not case.resolve:
            data.setdefault((case.provider, case.capability), case.options)
    for key, spec in AUTH_CASES.items():
        data[key] = spec["options"]
    return data


async def directory() -> list[Source]:
    settings = Settings.model_construct()
    http = HttpGateway(settings)
    try:
        registry = ProviderRegistry(build_adapters(settings, http))
        groups = categories()
        groups.update(publication().categories)
        needs = {m.id: m.auth.env for m in load_manifests() if m.auth and m.auth.required}
        needs["edgar-snapshot"] = "PERGAMON_FILINGS_DIR"
        needs["sec"] = "PERGAMON_CONTACT_EMAIL"
        options = examples()
        sources = []
        for adapter in registry.all():
            p = adapter.descriptor
            operations = []
            for op in p.capabilities:
                args = options.pop((p.id, op.id))
                fields = op.input_model.model_fields
                if args.keys() - fields.keys():
                    raise ValueError(f"Unknown example options for {p.id}/{op.id}")
                op.input_model.model_validate(args)
                operations.append(
                    Operation(
                        id=op.id,
                        summary=op.summary,
                        required=[k for k, f in fields.items() if f.is_required()],
                        optional=[k for k, f in fields.items() if not f.is_required()],
                        example=args,
                        check=operation_check(p.id, op.id),
                    )
                )
            sources.append(
                Source(
                    id=p.id,
                    name=p.name,
                    category=groups.pop(p.id),
                    license=p.license,
                    credit=p.attribution,
                    setting=needs.get(p.id),
                    website=p.homepage,
                    discovery_hosts=adapter.discovery_hosts or None,
                    operations=operations,
                )
            )
        if groups or options:
            raise ValueError(f"Unregistered sources or examples: {groups.keys()}, {options.keys()}")
        return sorted(sources, key=lambda s: s.name.casefold())
    finally:
        await http.close()


if __name__ == "__main__":
    providers = asyncio.run(directory())
    TASKS_OUTPUT.write_text(render_tasks(publication().tasks), encoding="utf-8")
    (OUTPUT.parent / "workflows.json").write_text(
        json.dumps(
            [item.model_dump(mode="json", exclude_none=True) for item in list_workflows()],
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    OUTPUT.write_text(
        json.dumps(
            [p.model_dump(mode="json", exclude_none=True) for p in providers],
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    names = {
        e.slug: e.name for e in Catalog.load().search(status="paid_excluded", limit=200).entries
    }
    names.update(EXTRA_NAMES)
    (OUTPUT.parent / "alternatives.json").write_text(
        json.dumps(
            [{**r.model_dump(mode="json"), "names": [names[s] for s in r.slugs]} for r in routes()],
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    (ROOT / "plugins/pergamon/publisher-hosts.txt").write_text(
        "".join(host + "\n" for host in sorted(p.host for p in publishers()))
    )
    count = sum(len(p.operations) for p in providers)
    print(f"Exported {len(providers)} providers and {count} operations")
