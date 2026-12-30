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
from pergamon.taxonomy import (
    PORTAL_CATEGORY,
    provider_categories,
)
from pergamon.taxonomy import categories as taxonomy_categories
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


GROUPS = {category.name: " ".join(category.providers) for category in taxonomy_categories()}


def categories() -> dict[str, str]:
    """Provider categories already listed, excluding manifests that publish themselves."""
    published = {manifest.id for manifest in load_manifests() if manifest.publication is not None}
    found = {
        provider: category
        for provider, category in provider_categories().items()
        if provider not in published
    }
    found.update({pub.id: PORTAL_CATEGORY for pub in publishers()})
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
        needs["dol-form5500"] = "PERGAMON_LAKEHOUSE_DIR"
        needs["osha-ita"] = "PERGAMON_LAKEHOUSE_DIR"
        needs["lakehouse-table"] = "PERGAMON_LAKEHOUSE_DIR"
        needs["faa-aircraft"] = "PERGAMON_LAKEHOUSE_DIR"
        needs["hrsa-340b"] = "PERGAMON_LAKEHOUSE_DIR"
        needs["sam-gov"] = "PERGAMON_SAM_API_KEY"
        needs["sec"] = "PERGAMON_CONTACT_EMAIL"
        needs["sec-fulltext"] = "PERGAMON_CONTACT_EMAIL"
        needs["sec-form-d"] = "PERGAMON_CONTACT_EMAIL"
        needs["sec-revenue-screens"] = "PERGAMON_CONTACT_EMAIL"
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
    from collections import Counter

    from pergamon.taxonomy import categories as category_definitions
    from pergamon.taxonomy import category_for

    task_cards = publication().tasks
    task_counts = Counter(
        category_for(task.providers[0]) or "Uncategorized" for task in task_cards
    )
    tasks_by_category: dict[str, list[str]] = {}
    for task in task_cards:
        category = category_for(task.providers[0]) or "Uncategorized"
        tasks_by_category.setdefault(category, []).append(task.title)
    summaries = []
    for category in category_definitions():
        members = [source for source in providers if source.category == category.name]
        summaries.append(
            {
                "name": category.name,
                "icon": category.icon,
                "description": category.description,
                "keywords": list(category.keywords),
                "example_question": category.example_question,
                "provider_count": len(members),
                "operation_count": sum(len(source.operations) for source in members),
                "task_count": task_counts[category.name],
                "sample_providers": [source.id for source in members[:5]],
            }
        )
    (OUTPUT.parent / "categories.json").write_text(
        json.dumps(summaries, ensure_ascii=False, indent=2) + "\n"
    )
    lines = [
        "# Pergamon data categories",
        "",
        "Generated from the shared provider taxonomy. Use `pergamon categories` or",
        "`pergamon://categories` for the live JSON directory. The explorer filters providers",
        "and task cards by these categories.",
        "",
        "| Category | Providers | Operations | Task cards | What it covers |",
        "|---|---:|---:|---:|---|",
    ]
    for row in summaries:
        lines.append(
            f"| **{row['name']}** | {row['provider_count']:,} | "
            f"{row['operation_count']:,} | {row['task_count']} | {row['description']} |"
        )
    lines += ["", "## Category guide", ""]
    for category, row in zip(category_definitions(), summaries, strict=True):
        lines += [
            f"### {category.name}",
            "",
            category.description,
            "",
            f"**Example question:** {category.example_question}",
            "",
            f"**Keywords:** {', '.join(category.keywords)}",
            "",
        ]
        task_names = tasks_by_category.get(category.name, [])
        if task_names:
            lines.append(f"**Task cards:** {' · '.join(task_names[:12])}"
                         + (" · …" if len(task_names) > 12 else ""))
            lines.append("")
        samples = row["sample_providers"]
        if samples:
            lines.append("**Provider examples:** " + ", ".join(f"`{p}`" for p in samples))
            lines.append("")
    Path("docs/categories.md").write_text("\n".join(lines) + "\n")
    count = sum(len(p.operations) for p in providers)
    print(f"Exported {len(providers)} providers and {count} operations")
