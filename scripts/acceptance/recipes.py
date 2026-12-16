"""Run the published examples on a real gateway and publish small, cited excerpts."""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import io
import json
import re
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, field_validator
from questions import Wire, server

from pergamon import __version__
from pergamon.providers.public_filings import DATASET_URL, README_URL
from pergamon.questions import Changes, Fact, Row
from pergamon.research import RecordCall
from pergamon.workflow_models import WorkflowInfo, WorkflowReport, WorkflowRequest

GALLERY = Path(__file__).resolve().parents[2] / "docs/assets/recipes.json"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GalleryItem(Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    title: str = Field(pattern=r"\S")
    summary: str = Field(pattern=r"\S")
    example: WorkflowRequest = Field(alias="recipe")

    @field_validator("example")
    @classmethod
    def portable(cls, value: WorkflowRequest) -> WorkflowRequest:
        if value.model_fields_set - {"workflow", "inputs", "limit"}:
            raise ValueError("A recipe can only set workflow, inputs and limit.")
        return value


def gallery_items(path: Path = GALLERY, *, only: str | None = None) -> list[GalleryItem]:
    entries = TypeAdapter(list[GalleryItem]).validate_json(path.read_bytes())
    if not entries or len({e.id for e in entries}) != len(entries):
        raise ValueError("Expected a nonempty gallery with unique recipe IDs")
    if only is not None:
        entries = [entry for entry in entries if entry.id == only]
        if not entries:
            raise ValueError(f"Unknown gallery recipe {only}")
    return entries


class Citation(Strict):
    source_urls: list[str]
    fetched_at: datetime
    attribution: str | None
    license: str | None


class Source(Strict):
    call: RecordCall
    provenance: Citation


class Excerpt(Strict):
    status: str
    rows: list[Row]
    sources: list[Source]
    limitations: list[str]


class Run(Strict):
    workflow: str
    recipe_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    rows: int
    csv_rows: int
    csv_sha256: str
    response_sha256: str
    preview_requests: int
    export_requests: int
    publisher_requests: int
    source_calls: int
    snapshot_sources: int
    refreshed_rows: int
    changes: Changes


class Results(Strict):
    version: str
    checked_at: datetime
    runs: list[Run]


FIELDS = {
    "prospect": (
        "title", "headquarters", "website", "annual_sales_range", "employee_range",
        "allbiz.title", "yellowpages.title", "allbiz.url", "yellowpages.url",
        "allbiz.headquarters", "yellowpages.headquarters", "allbiz.website", "yellowpages.website",
    ),
    "company": ("title", "jurisdiction", "role", "parent.title", "parent_lei"),
    "market": ("title", "naf", "department", "local_siret", "local_commune"),
    "hiring": ("title", "organization", "locations", "posted_at"),
    "spending": ("title", "recipient_name", "amount", "currency", "awarding_agency"),
    "financials": ("title", "observed_at", "value", "unit", "identifiers"),
    "paper": ("title", "doi", "venue", "europepmc.doi", "cited_by_doi"),
    "licenses": ("title", "jurisdiction", "industry", "status"),
    "growth-signals": ("title", "identifiers", "entity_type", "url", "comptroller.identifiers",
                       "license.identifiers", "tdlr.identifiers"),
    "counterparty-risk": ("title", "identifiers", "headquarters", "entity_type", "url"),
    "property-risk": ("title", "identifiers", "entity_type", "start_at", "location", "organizer",
                      "point.identifiers", "STATE"),
    "erate": (
        "application_number", "billed_entity_number", "billed_entity_name", "certified_date_time",
        "allowable_contract_date", "rfp_documents", "rfp_upload_date", "total_pre_discount_costs",
        "funding_commitment_request", "form_pdf", "funding_request_number", "ben", "spin_name", "contract_expiration_date",
        "has_voluntary_extension", "application.application_number",
    ),
    "monitor": ("title", "identifiers", "jurisdiction", "venue"),
}


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def value(row: Row, name: str) -> JsonValue:
    return row.fields[name].value


def identifier(row: Row, key: str, prefix: str = "") -> JsonValue:
    ids = value(row, prefix + "identifiers")
    if not isinstance(ids, dict) or not ids.get(key):
        raise ValueError(f"Missing {key} on {row.key}")
    return ids[key]


def check_rows(name: str, rows: list[Row]) -> None:
    require(rows, "No example records")
    if name == "company":
        require(identifier(rows[0], "lei") == "6354003LMZZAKOPXLX69", "Wrong child")
        require({str(value(r, "role")) for r in rows[1:]} == {"direct", "ultimate"}, "Roles")
        for row in rows[1:]:
            require(value(row, "parent_lei") == "INR2EJN1ERAN0W5ZP974", "Wrong parent")
            require(value(row, "parent.title") == "MICROSOFT CORPORATION", "Wrong name")
    elif name == "market":
        require(len({identifier(r, "siren") for r in rows}) == len(rows), "Duplicate SIREN")
        for row in rows:
            require(value(row, "naf") == "62.01Z" and value(row, "department") == "75", "Scope")
            require(
                str(value(row, "local_siret")).startswith(str(identifier(row, "siren"))),
                "Local establishment belongs to a different operator",
            )
    elif name == "hiring":
        for row in rows:
            require("engineer" in str(value(row, "title")).casefold(), "Wrong title")
            require(value(row, "organization") == "Stripe", "Different hiring board")
    elif name == "spending":
        for row in rows:
            require(
                identifier(row, "generated_internal_id")
                == identifier(row, "generated_internal_id", "award."),
                "Award mismatch",
            )
            require(identifier(row, "recipient_uei", "award."), "Recipient ID missing")
            require(
                value(row, "awarding_agency") and isinstance(value(row, "amount"), (int, float)),
                "Missing agency or amount",
            )
    elif name == "financials":
        for row in rows:
            require(
                identifier(row, "cik") == identifier(row, "cik", "issuer.") == "0000320193",
                "Issuer mismatch",
            )
            require(identifier(row, "concept") == "us-gaap:AccountsPayableCurrent", "Concept")
            require(value(row, "unit") == "USD" and value(row, "observed_at"), "Unit or date")
            require(identifier(row, "accession_number"), "Accession")
    elif name == "paper":
        doi = "10.1038/nature12373"
        require(value(rows[0], "doi") == value(rows[0], "europepmc.doi") == doi, "DOI mismatch")
        require(
            any("cited_by_doi" in r.fields and value(r, "cited_by_doi") == doi for r in rows),
            "Missing deposited references",
        )
    elif name == "licenses":
        for row in rows:
            require("STARBUCK" in str(value(row, "title")).upper(), "Wrong business")
            require(
                identifier(row, "license_id") and "Chicago" in str(value(row, "jurisdiction")),
                "License or jurisdiction",
            )
    elif name == "growth-signals":
        keys = {
            key
            for row in rows
            for key in (
                value(row, "identifiers").keys()
                if isinstance(value(row, "identifiers"), dict)
                else ()
            )
        }
        require({"license_number", "taxpayer_id"} <= keys, "Growth-signal identifiers missing")
    elif name == "counterparty-risk":
        keys = {
            key
            for row in rows
            for key in (
                value(row, "identifiers").keys()
                if isinstance(value(row, "identifiers"), dict)
                else ()
            )
        }
        require("usdot_number" in keys and value(rows[0], "title"), "Carrier missing")
        require("screening" in rows[0].gaps, "Missing qualification on the empty search")
    elif name == "property-risk":
        keys = {
            key
            for row in rows
            for key in (
                value(row, "identifiers").keys()
                if isinstance(value(row, "identifiers"), dict)
                else ()
            )
        }
        require({"dfirm_id", "flood_zone", "event_id"} <= keys, "Property-risk identifiers missing")
    elif name == "prospect":
        require(len(rows) == 1, "Expected a single site shared by the two directories")
        lead = rows[0]
        require("magnetic ticket" in str(value(lead, "title")).casefold(), "Wrong business")
        require("magticket.com" in str(value(lead, "website")), "Wrong business website")
        require(value(lead, "contact.1.name"), "Missing listed principal")
        require("yellowpages" in lead.links and lead.links["yellowpages"].status == "match",
                "Missing directory match")
    elif name == "erate":
        leads = [row for row in rows if row.key.startswith("form470:")]
        funded = [row for row in rows if row.key.startswith("frn:")]
        require(len(leads) == 3 and funded, "Missing applications or prior funding")
        for lead in leads:
            require(value(lead, "billed_entity_state") == "TX", "Wrong state")
            require(value(lead, "application_number") in value(lead, "form_pdf")["url"], "PDF")
        for frn in funded:
            require(value(frn, "ben") == value(frn, "application.billed_entity_number"), "BEN")
            require(value(frn, "funding_year") == "2026" and value(frn, "spin_name"), "Funding")
    elif name == "monitor":
        require(
            len(rows) == 2
            and identifier(rows[0], "doi") == "10.1038/nature12373"
            and identifier(rows[1], "lei") == "6354003LMZZAKOPXLX69",
            "Watchlist mismatch",
        )
    else:
        raise ValueError("Unknown recipe")


def sample(report: WorkflowReport, wire: Wire, item: WorkflowInfo | GalleryItem) -> Excerpt:
    name = report.recipe.workflow
    qualified = {"property-risk", "growth-signals", "counterparty-risk"}
    expected = "partial" if name in qualified or name == "prospect" else "complete"
    require(report.status == expected, f"{name} returned {report.status}")
    if name in qualified:
        require(len(report.sources) == 2 and all(not s.error for s in report.sources),
                "Both sources must respond")
        if name == "counterparty-risk":
            require(report.sources[1].status == "empty" and
                    report.sources[1].call.options.get("name", report.sources[1].call.options.get("query"))
                    == "Schneider National Carriers", "Unexpected screening result or query")
        if name == "property-risk":
            require(report.coverage.investigations["storm_state_fit"].verified > 0 and
                    all("scope" in r.gaps and r.links["point"].status == "match"
                        for r in report.rows if "point" in r.links), "Missing state fit")
        if name == "growth-signals":
            require(all(r.gaps or any(link.status == "unresolved" for link in r.links.values())
                        for r in report.rows), "Unqualified name association")
    require(report.recipe.query_hash() == item.example.query_hash(), "Recipe inputs changed")
    if isinstance(item, WorkflowInfo):
        check_rows(name, report.rows)
    else:
        require(report.rows and report.sources, f"No rows for {item.id}")
        if name == "monitor":
            require(all(s.records for s in report.sources), "Empty watchlist source")
    sources: list[Source] = []
    revisions = {
        r.facts.get("snapshot_revision")
        for s in report.sources
        if s.call.provider == "edgar-snapshot"
        for r in s.records
        if isinstance(r.facts.get("snapshot_revision"), str)
    }
    for source in report.sources:
        p = source.provenance
        if not p or not p.source_urls or not 200 <= p.upstream_status < 300:
            raise ValueError(
                f"Missing source receipt for {source.call.provider} {source.call.capability} "
                f"({source.error.code if source.error else source.status})"
            )
        require(all(url.startswith("https://") for url in p.source_urls), "Non-public source")
        if source.call.provider == "edgar-snapshot":
            # The import records a publisher README alongside the immutable data URLs.
            data_urls = [url for url in p.source_urls if url != README_URL]
            require(
                len(revisions) == 1
                and data_urls
                and all(
                    any(
                        re.fullmatch("[a-f0-9]{40}", str(revision))
                        and url.startswith(
                            (
                                f"{DATASET_URL}/tree/{revision}/sec/",
                                f"{DATASET_URL}/blob/{revision}/sec/",
                            )
                        )
                        for revision in revisions
                    )
                    for url in data_urls
                ),
                "Unpinned or missing data source",
            )
        else:
            require(
                all((url, p.upstream_status) in wire.successful for url in p.source_urls),
                "Receipt not observed on wire",
            )
        sources.append(
            Source(
                call=source.call,
                provenance=Citation(
                    source_urls=p.source_urls,
                    fetched_at=p.fetched_at,
                    attribution=p.attribution,
                    license=p.license,
                ),
            )
        )
    rows = []
    for row in report.rows:
        fields: dict[str, Fact] = {k: row.fields[k] for k in FIELDS[name] if k in row.fields}
        if name == "prospect":
            # Keep contact details off the public site. Publish the two profile links.
            association = row.links["yellowpages"].model_copy(
                update={"fields": [key for key in row.links["yellowpages"].fields if key in fields]}
            )
            rows.append(Row(key=row.key, fields=fields, gaps=row.gaps,
                            links={"yellowpages": association}))
        elif name in qualified:
            rows.append(Row(key=row.key, fields=fields, gaps=row.gaps, links=row.links))
        else:
            rows.append(Row(key=row.key, fields=fields))
    return Excerpt(
        status=report.status, rows=rows, sources=sources, limitations=report.coverage.limitations
    )


async def exercise(
    client: httpx.AsyncClient,
    wire: Wire,
    item: WorkflowInfo | GalleryItem,
) -> tuple[Run, Excerpt]:
    path = "/v1/workflows/run"
    payload = item.example.model_dump(mode="json", exclude_none=True)
    start = len(wire.hosts)
    wire.guard = True
    preview = (await client.post(path, json={**payload, "preview": True})).raise_for_status()
    plan = WorkflowReport.model_validate_json(preview.content)
    preview_count = len(wire.hosts) - start
    require(plan.status == "preview" and plan.calls and not preview_count, "Offline preview")
    wire.guard = False
    response = (await client.post(path, json=payload)).raise_for_status()
    report = WorkflowReport.model_validate_json(response.content)
    require(plan.calls == report.calls and plan.alternatives == report.alternatives, "Plan drift")
    public = sample(report, wire, item)
    count = len(wire.hosts) - start
    wire.guard = True
    exported = (await client.post("/v1/workflows/export", json=response.json())).raise_for_status()
    extra = len(wire.hosts) - start - count
    require(not extra, "Export contacted a publisher")
    rows = list(csv.DictReader(io.StringIO(exported.text)))
    for row, line in zip(report.rows, rows, strict=True):
        require(row.key == line["row_key"], "CSV changed a row key")
        refs = json.loads(line["field_sources"])
        require(set(refs) == set(row.fields), "Missing CSV references")
        for name, cell in row.fields.items():
            ref = refs[name]
            require(
                ref["record_id"] == cell.record_id
                and ref["path"] == cell.path
                and ref["source_urls"] == public.sources[cell.source].provenance.source_urls,
                "CSV citation drift",
            )
    wire.guard = False
    again = report.refresh().model_dump(mode="json", exclude_none=True)
    next_response = (await client.post(path, json=again)).raise_for_status()
    refreshed = WorkflowReport.model_validate_json(next_response.content)
    sample(refreshed, wire, item)
    require(
        not any(s.provenance and s.provenance.cache_hit for s in refreshed.sources),
        "Refresh reused a cached answer",
    )
    if not refreshed.changes:
        raise ValueError("No change report")
    source_count = sum(s.call.provider == "edgar-snapshot" for s in report.sources)
    require(count or source_count == len(report.sources), "No wire evidence")
    receipt = Run(
        workflow=item.id,
        recipe_sha256=report.recipe.query_hash(),
        rows=len(report.rows),
        csv_rows=len(rows),
        csv_sha256=hashlib.sha256(exported.content).hexdigest(),
        response_sha256=hashlib.sha256(response.content).hexdigest(),
        preview_requests=preview_count,
        export_requests=extra,
        publisher_requests=count,
        snapshot_sources=source_count,
        source_calls=len(report.sources),
        refreshed_rows=len(refreshed.rows),
        changes=refreshed.changes,
    )
    return receipt, public


async def main(
    output: Path, examples: Path | None, gallery: bool = False, only: str | None = None
) -> int:
    results: list[Run] = []
    samples: dict[str, Excerpt] = {}
    async with server(False) as (client, wire):
        if gallery:
            entries = gallery_items(only=only)
        else:
            directory = (await client.get("/v1/workflows")).raise_for_status()
            entries = TypeAdapter(list[WorkflowInfo]).validate_json(directory.content)
            require({e.id for e in entries} == set(FIELDS), "Missing workflow")
            if only:
                entries = [e for e in entries if e.id == only]
                require(entries, "Unknown workflow")
        for item in entries:
            try:
                receipt, example = await exercise(client, wire, item)
            except (ValueError, httpx.HTTPError) as error:
                print(item.id, type(error).__name__, str(error)[:180], flush=True)
                continue
            print(item.id, receipt.rows, "rows checked, exported and refreshed", flush=True)
            results.append(receipt)
            samples[item.id] = example
    if len(samples) != len(entries):
        return 1
    report = Results(version=__version__, checked_at=datetime.now(UTC), runs=results)
    await asyncio.to_thread(output.write_text, report.model_dump_json(indent=2) + "\n")
    if examples:
        await asyncio.to_thread(
            examples.write_bytes,
            TypeAdapter(dict[str, Excerpt]).dump_json(samples, indent=2, exclude_none=True) + b"\n",
        )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--examples", type=Path, help="Write built-in workflow excerpts")
    target.add_argument("--gallery", action="store_true", help="Exercise the public recipe gallery")
    parser.add_argument("--only", metavar="ID", help="Exercise one workflow or gallery recipe")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.output, args.examples, args.gallery, args.only)))
