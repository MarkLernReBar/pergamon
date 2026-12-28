"""Compact answer pages over a validated workflow report. No publisher access.

``answers`` projects the rows a caller can act on: one E-rate application per row with
its linked prior funding and bid documents, one company per row with its parent
evidence, and one concise row per record for the other named workflows. ``detail``
reopens the original cited rows for one answer. Every answer also carries compact
provenance for its supporting records and, when those records publish follow-up
reads, the reads as preview agent requests. The caller validates the report first
(see :meth:`pergamon.workflow_models.WorkflowReport.revalidated`); these functions read
saved rows only and never claim a page is the whole answer — coverage, limitations and
every gap or conflict stay visible.
"""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from math import ceil
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from pergamon.brief import PAGE_SIZE
from pergamon.contracts import ExecuteRequest
from pergamon.errors import CapabilityNotFound, InvalidOptions, ProviderNotFound
from pergamon.exports import ExportRejected, ExportStatus, cited_rows, result_status
from pergamon.primitives import PrimitiveKind
from pergamon.questions import Coverage, Fact, Row
from pergamon.registry import ProviderRegistry
from pergamon.research import NotShown, Record, SourceResult, name_left_out
from pergamon.tables import _csv_text, csv_lines
from pergamon.workflow_models import Erate, Prospect, WorkflowReport

ANSWER_PAGE_SIZE = PAGE_SIZE  # Five answers first; the detail stays one call away.

# Company rows embed a confirmed parent or issuer record under this relation prefix.
_ATTACHED_RELATIONS = ("child", "issuer")

# Concise per-workflow field picks, in display order, from existing row facts.
_WORKFLOW_FACTS: dict[str, tuple[str, ...]] = {
    "company": (
        "legal_name",
        "jurisdiction",
        "headquarters",
        "status",
        "child_lei",
        "parent_lei",
        "category",
        "relationship_status",
        "exception_reason",
    ),
    "erate": (
        "billed_entity_number",
        "billed_entity_city",
        "billed_entity_state",
        "applicant_type",
        "certified_date_time",
        "allowable_contract_date",
        "form_version",
    ),
    "hiring": (
        "description_match",
        "organization",
        "locations",
        "employment_type",
        "workplace_type",
        "compensation",
        "posted_at",
        "valid_through",
    ),
    "spending": (
        "recipient_name",
        "recipient_location",
        "amount",
        "currency",
        "awarding_agency",
        "start_date",
        "end_date",
    ),
}
_GENERIC_FACTS = ("identifiers", "kind", "published_at", "updated_at")
# What a wrong reading would cost most: where the company is on the web, whether the record still
# holds, and what its numbers count. ``dimensions`` has the unit, relation, scope and dates of one.
_FIRST_FACTS = (
    "website",
    "web_page",
    "status",
    "license_status",
    "status_label",
    "usdot_status",
    "metric",
    "value",
    "dimensions",
    "observed_at",
    "equipment",
    "counts_note",
    "counts_filed",
    "role",
    "count_is",
    "expiration_date",
    "effective_date",
    "as_of",
)
_GENERIC_SKIP = frozenset(
    {"id", "title", "url", "summary", "description", "description_match", "entity_type", "labels"}
)
_FACT_CHARS = 240
# For all facts of one row. A first fact may be longer than the others, up to all of it.
_ROW_CHARS = 3_000

# Follow-up reads stay bounded: one answer never carries an unbounded action list.
_ACTION_LIMIT = 6
_PROVENANCE_LIMIT = 8


class DirectoryPreview(BaseModel, extra="forbid"):
    """Send to research to preview possible directory matches for a license holder."""

    topic: Literal["agent"] = "agent"
    query: Literal["workflow prospect"] = "workflow prospect"
    inputs: dict[str, str]
    preview: Literal[True] = True


class RecordProvenance(BaseModel, extra="forbid"):
    """Compact published provenance for one supporting record behind an answer."""

    record_id: str
    provider: str
    kind: PrimitiveKind | None = Field(
        default=None,
        description="How the publisher models the record. A notice buyer contact point is "
        "an organization, not a person.",
    )
    url: str | None = Field(default=None, description="The record's own publisher link.")
    fetched_at: str | None = Field(
        default=None, description="When the publisher returned the record, ISO 8601."
    )
    published_at: str | None = Field(
        default=None, description="Publication date the record itself carries, when it has one."
    )


class RecordAction(BaseModel, extra="forbid"):
    """One follow-up publisher read as a preview agent request, consumable verbatim.

    Pass the whole object (or its ``model_dump()``) to ``AgentRequest`` unchanged: the
    monitor workflow replays exactly the call the supporting record generated, including
    its opaque ids. Reads stay at the grain the publisher models; a notice buyer
    contact point is the buyer organization, not a person.
    """

    topic: Literal["agent"] = "agent"
    query: Literal["workflow monitor"] = "workflow monitor"
    inputs: dict[str, JsonValue] = Field(
        description='Calls carry the read as {"provider", "capability", "options"}.'
    )
    preview: Literal[True] = True


class ProspectTotals(BaseModel, extra="forbid"):
    rows: int
    with_named_people: int
    with_listed_email: int
    with_phone: int
    multiple_directories: int
    conflicting_fields: int


class AnswerRow(BaseModel, extra="forbid"):
    """One concise answer. ``flags`` carries every gap or disagreement the reader must see."""

    key: str = Field(min_length=1, description="Stable primary row key; pass it to detail().")
    name: str | None = Field(default=None, description="Buyer, company, job or record name.")
    url: str | None = Field(default=None, description="Usable publisher link for this answer.")
    facts: dict[str, JsonValue] = Field(
        default_factory=dict,
        description="A bounded set of cited values. This is not the full record; use detail().",
    )
    not_shown: NotShown | None = Field(
        default=None, description="Fields that the saved row has and that facts leave out."
    )
    directories: list[str] | None = None
    directory_preview: DirectoryPreview | None = None
    listed_people: int | None = None
    providers: list[str] = Field(
        default_factory=list,
        description="Distinct prior service provider names from linked E-rate FRN records.",
    )
    prior_cost_usd: str | None = Field(
        default=None,
        description="Summed unique FRN pre-discount costs in USD, two decimals. Absent when "
        "no linked FRN reported a usable cost; the flags say why.",
    )
    prior_funding_records: int | None = Field(
        default=None, description="Linked prior FRN rows, counted once each (E-rate)."
    )
    records_without_usable_cost: int | None = None
    documents: int | None = Field(default=None, description="Linked bid document rows (E-rate).")
    actions: list[RecordAction] = Field(
        default_factory=list,
        description="Deduped preview agent requests replaying the follow-up reads the "
        "supporting records themselves publish, their related reads first then the record "
        "detail. Bounded per answer, and restricted to registered reads when a registry "
        "is supplied to answers().",
    )
    provenance: list[RecordProvenance] = Field(
        default_factory=list,
        description="Compact provenance for the supporting records, primary first, bounded "
        "and deduped; the full citation stays in detail().",
    )
    flags: dict[str, str] = Field(
        default_factory=dict,
        description="Missing checks, conflicts and caveats. Keys prefixed with a row key "
        "belong to that linked row.",
    )


class ErateTotals(BaseModel, extra="forbid"):
    """Only confirmed links and observed amounts across all collected answers."""

    applications: int
    applications_with_linked_funding: int
    prior_funding_records: int
    prior_funding_year: int
    observed_pre_discount_cost_usd: str | None
    records_without_usable_cost: int
    bid_documents: int


class AnswerPage(BaseModel, extra="forbid"):
    """One page of answer rows over a saved workflow report."""

    kind: Literal["answers"] = "answers"
    status: ExportStatus
    workflow: str
    page: int = Field(ge=1)
    pages: int = Field(ge=1)
    total: int = Field(ge=0, description="Answer rows in this report, across all pages.")
    prospect_totals: ProspectTotals | None = None
    erate_totals: ErateTotals | None = None
    rows: list[AnswerRow]
    coverage: Coverage = Field(
        description="The report's own coverage. Its total is the publisher's count for the "
        "whole query window, not this report or this page."
    )
    next_search: JsonValue | None = Field(
        default=None, description="Next E-rate page request while the query window continues."
    )
    unlinked: list[str] = Field(
        default_factory=list,
        description="Row keys that declare a link but attach to no answer. None of them is "
        "counted in any answer.",
    )


class RowDetail(BaseModel, extra="forbid"):
    """The original cited rows behind one answer, with sources renumbered to match."""

    kind: Literal["detail"] = "detail"
    status: ExportStatus
    workflow: str
    key: str = Field(description="Primary answer key of the group.")
    requested: str = Field(description="Exactly the key the caller asked for.")
    rows: list[Row] = Field(description="Original rows, citations reindexed onto sources.")
    sources: list[SourceResult]
    coverage: Coverage


@dataclass(frozen=True)
class _Group:
    primary: Row
    children: list[Row] = field(default_factory=list)


@dataclass(frozen=True)
class _Layout:
    workflow: str
    groups: list[_Group]
    unlinked: list[str]


def _text(cell: Fact | None) -> str | None:
    if cell is not None and isinstance(cell.value, str) and cell.value.strip():
        return cell.value
    return None


def _url_of(cell: Fact | None) -> str | None:
    if cell is not None and isinstance(cell.value, dict):
        url = cell.value.get("url")
        if isinstance(url, str) and url:
            return url
    return None


def _money(value: JsonValue) -> Decimal | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _size(value: JsonValue) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _short(value: JsonValue) -> bool:
    return _size(value) <= _FACT_CHARS


def _gaps(entries: list[tuple[Row, str]]) -> dict[str, str]:
    merged: dict[str, str] = {}
    for row, prefix in entries:
        for name, message in row.gaps.items():
            merged[prefix + name] = message
    return merged


def _conflict_flags(entries: list[tuple[Row, str]]) -> dict[str, str]:
    flags: dict[str, str] = {}
    for row, prefix in entries:
        for name, cells in row.conflicts.items():
            flags[f"conflicts:{prefix}{name}"] = (
                f"{len(cells)} cited values disagree; open the row detail for each."
            )
    return flags


def _row_flags(entries: list[tuple[Row, str]]) -> dict[str, str]:
    return {**_gaps(entries), **_conflict_flags(entries)}


def _record_index(report: WorkflowReport) -> dict[tuple[int, str], Record]:
    """Saved records by (source position, record id). The first copy of a record wins."""
    index: dict[tuple[int, str], Record] = {}
    for position, source in enumerate(report.sources):
        for record in source.records:
            index.setdefault((position, record.id), record)
    return index


def _published_at(record: Record) -> str | None:
    value = record.facts.get("published_at")
    return value if isinstance(value, str) else None


def _offered(call: ExecuteRequest, registry: ProviderRegistry | None) -> bool:
    """Offer a read only when the capability is registered in this deployment."""
    if registry is None:
        return True
    try:
        registry.capability(call.provider, call.capability)
    except (ProviderNotFound, CapabilityNotFound):
        return False
    return True


def _action(call: ExecuteRequest) -> RecordAction:
    return RecordAction(
        inputs={
            "calls": [
                {"provider": call.provider, "capability": call.capability, "options": call.options}
            ]
        }
    )


@dataclass(frozen=True)
class _Project:
    """Per-report cited-record lookup and the follow-up reads those records publish."""

    report: WorkflowReport
    index: dict[tuple[int, str], Record]
    registry: ProviderRegistry | None = None

    def support(
        self, entries: list[tuple[Row, str]]
    ) -> tuple[list[RecordProvenance], list[RecordAction]]:
        """Compact provenance and deduped follow-up reads for the cited supporting records."""
        provenance: list[RecordProvenance] = []
        actions: list[RecordAction] = []
        seen_records: set[tuple[int, str]] = set()
        seen_actions: set[str] = set()
        for row, _prefix in entries:
            for cell in row.fields.values():
                identity = (cell.source, cell.record_id)
                if identity in seen_records or (record := self.index.get(identity)) is None:
                    continue
                seen_records.add(identity)
                source = self.report.sources[cell.source]
                if len(provenance) < _PROVENANCE_LIMIT:
                    provenance.append(
                        RecordProvenance(
                            record_id=record.id,
                            provider=source.call.provider,
                            kind=record.kind,
                            url=record.url,
                            fetched_at=(
                                source.provenance.fetched_at.isoformat()
                                if source.provenance
                                else None
                            ),
                            published_at=_published_at(record),
                        )
                    )
                for call in (*record.related, *([record.detail] if record.detail else [])):
                    key = json.dumps([call.provider, call.capability, call.options], sort_keys=True)
                    if key in seen_actions or not _offered(call, self.registry):
                        continue
                    seen_actions.add(key)
                    if len(actions) < _ACTION_LIMIT:
                        actions.append(_action(call))
        return provenance, actions


def _facts(row: Row, workflow: str) -> dict[str, JsonValue]:
    facts: dict[str, JsonValue] = {}
    for name in (*_WORKFLOW_FACTS.get(workflow, ()), *_GENERIC_FACTS):
        cell = row.fields.get(name)
        if (
            cell is not None
            and name not in facts
            and (name == "description_match" or _short(cell.value))
        ):
            facts[name] = cell.value
    room = _ROW_CHARS - _size(facts)
    # The others follow in the order of their record, which starts with what it is about.
    for name in dict.fromkeys((*_FIRST_FACTS, *row.fields)):
        cell = row.fields.get(name)
        if cell is None or name in facts or name in _GENERIC_SKIP:
            continue
        if name not in _FIRST_FACTS and not _short(cell.value):
            continue
        if (size := _size({name: cell.value})) <= room:
            facts[name] = cell.value
            room -= size
    return facts


def left_out(row: Row, facts: dict[str, JsonValue]) -> NotShown | None:
    """Name what a row has and its answer does not show, so that it never reads as unknown.

    ``listed_people`` counts the contacts. Their fields are not named, because an answer about one
    person must not mention the others.
    """
    names = [
        name
        for name in row.fields
        if name not in facts
        and name not in ("id", "title", "url")
        and not name.startswith("contact.")
    ]
    return name_left_out(names, "part=detail with the key of this row returns them.")


def _shared_bens(groups: list[_Group]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for group in groups:
        ben = _text(group.primary.fields.get("billed_entity_number"))
        if ben:
            counts[ben] += 1
    return {ben: count for ben, count in counts.items() if count > 1}


def _erate_layout(report: WorkflowReport) -> _Layout:
    """Group E-rate rows per application: confirmed links only, one FRN row counted once."""
    primaries = [row for row in report.rows if row.key.startswith("form470:")]
    waiting: dict[str, list[Row]] = {}
    unlinked: list[str] = []
    for row in report.rows:
        if row.key.startswith("form470:"):
            continue
        link = row.links.get("application")
        cell = row.fields.get("application.application_number")
        number = cell.value if cell is not None and isinstance(cell.value, str) else ""
        if link is None or link.status != "match" or not number:
            unlinked.append(row.key)
            continue
        waiting.setdefault(number, []).append(row)
    groups: list[_Group] = []
    for primary in primaries:
        cell = primary.fields.get("application_number")
        number = cell.value if cell is not None and isinstance(cell.value, str) else ""
        children = waiting.pop(number, []) if number else []
        groups.append(_Group(primary=primary, children=children))
    unlinked.extend(row.key for pending in waiting.values() for row in pending)
    return _Layout(workflow="erate", groups=groups, unlinked=unlinked)


def _embedded_refs(row: Row) -> frozenset[tuple[int, str]] | None:
    """Identity of the record a confirmed company-style link embeds, else None."""
    for relation in _ATTACHED_RELATIONS:
        link = row.links.get(relation)
        if link is None or link.status != "match":
            continue
        refs = frozenset(
            (cell.source, cell.record_id)
            for name, cell in row.fields.items()
            if name.startswith(relation + ".")
        )
        if refs:
            return refs
    return None


def _attach_to_primaries(
    primaries: list[Row], attached: list[tuple[Row, frozenset[tuple[int, str]]]], workflow: str
) -> _Layout:
    groups: list[_Group] = []
    remaining = attached
    for primary in primaries:
        keys = {(cell.source, cell.record_id) for cell in primary.fields.values()}
        mine = [entry for entry in remaining if entry[1] & keys]
        remaining = [entry for entry in remaining if not (entry[1] & keys)]
        groups.append(_Group(primary=primary, children=[row for row, _ in mine]))
    return _Layout(workflow=workflow, groups=groups, unlinked=[row.key for row, _ in remaining])


def _company_layout(report: WorkflowReport) -> _Layout:
    """Group parent evidence under the requested company; keep candidates as flat rows."""
    primaries = [row for row in report.rows if _text(row.fields.get("role")) == "child"]
    if not primaries:
        primaries = []
        attached: list[tuple[Row, frozenset[tuple[int, str]]]] = []
        for row in report.rows:
            refs = _embedded_refs(row)
            if refs is None:
                primaries.append(row)
            else:
                attached.append((row, refs))
        return _attach_to_primaries(primaries, attached, "company")
    attached = []
    unlinked: list[str] = []
    for row in report.rows:
        if _text(row.fields.get("role")) == "child":
            continue
        refs = _embedded_refs(row)
        if refs is None:
            unlinked.append(row.key)
        else:
            attached.append((row, refs))
    layout = _attach_to_primaries(primaries, attached, "company")
    return _Layout(workflow="company", groups=layout.groups, unlinked=unlinked + layout.unlinked)


def _layout(report: WorkflowReport) -> _Layout:
    if isinstance(report.recipe, Erate):
        return _erate_layout(report)
    if report.recipe.workflow == "company":
        return _company_layout(report)
    return _Layout(
        workflow=report.recipe.workflow,
        groups=[_Group(primary=row) for row in report.rows],
        unlinked=[],
    )


def _next_search(report: WorkflowReport) -> JsonValue | None:
    recipe = report.recipe
    if not isinstance(recipe, Erate):
        return None
    total = report.coverage.total
    current = recipe.inputs.page
    if total is not None and current * recipe.limit < total and current < 10_000:
        return {
            "topic": "agent",
            "query": f"workflow {recipe.workflow}",
            "preview": True,
            "inputs": {**recipe.inputs.model_dump(mode="json"), "page": current + 1},
            "limit": recipe.limit,
            "fresh": recipe.fresh,
        }
    return None


def _erate_answer(group: _Group, shared: dict[str, int], project: _Project) -> AnswerRow:
    primary = group.primary
    facts = _facts(primary, "erate")
    providers: set[str] = set()
    total = Decimal(0)
    counted: set[str] = set()
    frn_count = 0
    documents = 0
    priced = 0
    flags: dict[str, str] = {}
    entries: list[tuple[Row, str]] = [(primary, "")]
    for child in group.children:
        entries.append((child, f"{child.key}:"))
        if child.key in counted:
            continue  # One linked row is counted once, even if a merge repeats it.
        counted.add(child.key)
        if child.key.startswith("frn:"):
            frn_count += 1
            spin = _text(child.fields.get("spin_name"))
            if spin:
                providers.add(spin)
            cell = child.fields.get("total_pre_discount_costs")
            cost = _money(cell.value) if cell is not None else None
            if "total_pre_discount_costs" in child.conflicts:
                flags[f"{child.key}:prior_cost"] = (
                    "Conflicting pre-discount costs. Excluded from the observed sum."
                )
            elif cost is None:
                flags[f"{child.key}:prior_cost"] = (
                    "No usable total_pre_discount_costs value was published for this FRN; "
                    "it is excluded from the summed prior cost."
                )
            else:
                total += cost
                priced += 1
        elif child.key.startswith("rfp:"):
            documents += 1
    flags.update(_row_flags(entries))
    provenance, actions = project.support(entries)
    ben = _text(primary.fields.get("billed_entity_number"))
    if ben is not None and (count := shared.get(ben)):
        flags["shared_ben"] = (
            f"Billed entity {ben} has {count} applications in this result. Prior funding is "
            "matched per billed entity, so its FRN records are listed under one application."
        )
    return AnswerRow(
        key=primary.key,
        name=_text(primary.fields.get("billed_entity_name")),
        url=_url_of(primary.fields.get("form_pdf")),
        facts=facts,
        not_shown=left_out(primary, facts),
        providers=sorted(providers),
        prior_cost_usd=f"{total:.2f}" if priced else None,
        records_without_usable_cost=frn_count - priced,
        prior_funding_records=frn_count,
        documents=documents,
        actions=actions,
        provenance=provenance,
        flags=flags,
    )


def _company_answer(group: _Group, project: _Project) -> AnswerRow:
    primary = group.primary
    parents: dict[str, JsonValue] = {}
    for child in group.children:
        role = _text(child.fields.get("role"))
        if role not in ("direct", "ultimate") or role in parents:
            continue
        entry: dict[str, JsonValue] = {}
        for cell_name, target in (
            ("status", "status"),
            ("exception_reason", "exception_reason"),
            ("parent.title", "name"),
            ("parent_lei", "lei"),
        ):
            value = _text(child.fields.get(cell_name))
            if value:
                entry[target] = value
        parents[role] = entry
    facts = _facts(primary, "company")
    if parents:
        facts = {**facts, "parents": parents}
    entries = [(primary, ""), *[(child, f"{child.key}:") for child in group.children]]
    provenance, actions = project.support(entries)
    return AnswerRow(
        key=primary.key,
        name=_text(primary.fields.get("legal_name")) or _text(primary.fields.get("title")),
        url=_text(primary.fields.get("url")),
        facts=facts,
        not_shown=left_out(primary, facts),
        actions=actions,
        provenance=provenance,
        flags=_row_flags(entries),
    )


def _prospect_answer(row: Row, recipe: Prospect, project: _Project) -> AnswerRow:
    name = _text(row.fields.get("title")) or _text(row.fields.get("legal_name"))
    keys = (
        "address",
        "headquarters",
        "event_date",
        "license_description",
        "license_number",
        "account_number",
        "legal_name",
        "website",
        "web_page",
        "status",
        "license_status",
        "expiration_date",
        "phone",
        "emails",
        "employee_range",
        "annual_sales_range",
        "industry",
        "bbb.rating",
        "accredited",
        "complaints_last_3_years",
        "contact.1.name",
        "contact.1.roles",
        "contact.1.emails",
        "contact.1.email",
    )
    facts = {
        k: row.fields[k].value for k in keys if k in row.fields and _short(row.fields[k].value)
    }
    directories = [p for p in ("allbiz", "bbb", "yellowpages") if p + ".title" in row.fields]
    follow = None
    if recipe.inputs.mode in ("new_licenses", "moves") and name and 2 <= len(name) <= 120:
        follow = DirectoryPreview(inputs={"query": name, "location": recipe.inputs.location})
    provenance, actions = project.support([(row, "")])
    return AnswerRow(
        key=row.key,
        name=name,
        url=_text(row.fields.get("url")),
        facts=facts,
        not_shown=left_out(row, facts),
        directories=directories,
        directory_preview=follow,
        listed_people=sum(k.startswith("contact.") and k.endswith(".name") for k in row.fields),
        actions=actions,
        provenance=provenance,
        flags=_row_flags([(row, "")]),
    )


def _prospect_totals(rows: list[Row], answers: list[AnswerRow]) -> ProspectTotals:
    def has_email(row: Row) -> bool:
        return any(
            (k == "emails" or k.endswith((".emails", ".email"))) and bool(v.value)
            for k, v in row.fields.items()
        )

    return ProspectTotals(
        rows=len(rows),
        with_named_people=sum(bool(a.listed_people) for a in answers),
        with_listed_email=sum(has_email(row) for row in rows),
        with_phone=sum("phone" in row.fields for row in rows),
        multiple_directories=sum(len(a.directories or []) > 1 for a in answers),
        conflicting_fields=sum(len(row.conflicts) for row in rows),
    )


def _record_answer(row: Row, workflow: str, project: _Project) -> AnswerRow:
    provenance, actions = project.support([(row, "")])
    facts = _facts(row, workflow)
    return AnswerRow(
        key=row.key,
        name=_text(row.fields.get("title")),
        url=_text(row.fields.get("url")),
        facts=facts,
        not_shown=left_out(row, facts),
        actions=actions,
        provenance=provenance,
        flags=_row_flags([(row, "")]),
    )


def _status(report: WorkflowReport, operation: str) -> ExportStatus:
    try:
        return result_status(report, operation)
    except ExportRejected as error:
        raise InvalidOptions(error.message) from error


def answers(
    report: WorkflowReport, page: int = 1, *, registry: ProviderRegistry | None = None
) -> AnswerPage:
    """Project a validated report into one page of concise answers.

    The report must already be validated (``WorkflowReport.revalidated``); no publisher
    is contacted. ``total`` counts the answers in this report only. Every unattached
    linked row is named in ``unlinked`` and counted nowhere. Each row carries compact
    provenance for its supporting records and their published follow-up reads as preview
    agent requests; pass a ``registry`` to offer only registered reads.
    """
    status = _status(report, "an answer page")
    layout = _layout(report)
    shared = _shared_bens(layout.groups) if layout.workflow == "erate" else {}
    project = _Project(report=report, index=_record_index(report), registry=registry)
    rows = [
        _erate_answer(group, shared, project)
        if layout.workflow == "erate"
        else _company_answer(group, project)
        if layout.workflow == "company"
        else _prospect_answer(group.primary, report.recipe, project)
        if isinstance(report.recipe, Prospect)
        else _record_answer(group.primary, layout.workflow, project)
        for group in layout.groups
    ]
    totals = None
    if isinstance(report.recipe, Erate):
        amounts = [Decimal(r.prior_cost_usd) for r in rows if r.prior_cost_usd is not None]
        totals = ErateTotals(
            applications=len(rows),
            applications_with_linked_funding=sum(bool(r.prior_funding_records) for r in rows),
            prior_funding_records=sum(r.prior_funding_records or 0 for r in rows),
            prior_funding_year=report.recipe.inputs.funding_year - 1,
            observed_pre_discount_cost_usd=f"{sum(amounts):.2f}" if amounts else None,
            records_without_usable_cost=sum(r.records_without_usable_cost or 0 for r in rows),
            bid_documents=sum(r.documents or 0 for r in rows),
        )
    total = len(rows)
    pages = max(1, ceil(total / PAGE_SIZE))
    if not 1 <= page <= pages:
        raise InvalidOptions(f"Page must be between 1 and {pages}.")
    start = (page - 1) * PAGE_SIZE
    return AnswerPage(
        status=status,
        workflow=layout.workflow,
        page=page,
        pages=pages,
        total=total,
        erate_totals=totals,
        prospect_totals=_prospect_totals(report.rows, rows)
        if isinstance(report.recipe, Prospect)
        else None,
        rows=rows[start : start + PAGE_SIZE],
        coverage=report.coverage,
        next_search=_next_search(report),
        unlinked=layout.unlinked,
    )


def _citations(report: WorkflowReport, rows: list[Row]) -> dict[str, JsonValue]:
    citations: dict[str, JsonValue] = {}
    for row in rows:
        grouped: dict[tuple[int, str], tuple[dict[str, JsonValue], dict[str, JsonValue]]] = {}
        for name, cell in row.fields.items():
            identity = (cell.source, cell.record_id)
            found = grouped.get(identity)
            if found is None:
                source = report.sources[cell.source]
                provenance = source.provenance
                urls: list[JsonValue] = (
                    list[JsonValue](provenance.source_urls) if provenance else []
                )
                entry: dict[str, JsonValue] = {
                    "provider": source.call.provider,
                    "source_urls": urls,
                    "record_id": cell.record_id,
                }
                paths: dict[str, JsonValue] = {}
                grouped[identity] = (entry, paths)
            else:
                entry, paths = found
            paths[name] = cell.path
        citations[row.key] = [{**entry, "fields": paths} for entry, paths in grouped.values()]
    return citations


def _detailed_conflicts(
    report: WorkflowReport, entries: list[tuple[Row, str]]
) -> dict[str, JsonValue]:
    out: dict[str, JsonValue] = {}
    for row, prefix in entries:
        for name, cells in row.conflicts.items():
            detailed: list[JsonValue] = []
            for cell in cells:
                provenance = report.sources[cell.source].provenance
                urls: list[JsonValue] = (
                    list[JsonValue](provenance.source_urls) if provenance else []
                )
                detailed.append(
                    {
                        "value": cell.value,
                        "provider": report.sources[cell.source].call.provider,
                        "record_id": cell.record_id,
                        "path": cell.path,
                        "source_urls": urls,
                    }
                )
            out[prefix + name] = detailed
    return out


def _document_urls(children: list[Row]) -> list[str]:
    urls: list[str] = []
    for child in children:
        if child.key.startswith("rfp:") and (url := _url_of(child.fields.get("rfp_documents"))):
            urls.append(url)
    return urls


def _erate_csv(report: WorkflowReport, recipe: Erate, layout: _Layout) -> str:
    shared = _shared_bens(layout.groups)
    project = _Project(report=report, index=_record_index(report))
    prior_year = recipe.inputs.funding_year - 1
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)

    def line(cells: list[str]) -> str:
        buffer.seek(0)
        buffer.truncate(0)
        writer.writerow(cells)
        return buffer.getvalue()

    parts = [
        line(
            [
                "application_number",
                "application_key",
                "billed_entity_name",
                "billed_entity_number",
                "billed_entity_city",
                "billed_entity_state",
                "applicant_type",
                "certified_date_time",
                "allowable_contract_date",
                "filing_link",
                "prior_funding_year",
                "prior_providers",
                "prior_cost_usd_before_discounts",
                "prior_funding_records",
                "bid_documents",
                "bid_document_links",
                "missing_evidence",
                "conflicting_evidence",
                "flags",
                "record_citations",
                "research_status",
                "scope",
                "limitations",
            ]
        )
    ]
    for group in layout.groups:
        answer = _erate_answer(group, shared, project)
        primary = group.primary
        entries = [(primary, ""), *[(child, f"{child.key}:") for child in group.children]]
        facts = answer.facts
        number = _text(primary.fields.get("application_number")) or ""
        parts.append(
            line(
                [
                    _csv_text(number),
                    _csv_text(primary.key),
                    _csv_text(answer.name),
                    _csv_text(facts.get("billed_entity_number")),
                    _csv_text(facts.get("billed_entity_city")),
                    _csv_text(facts.get("billed_entity_state")),
                    _csv_text(facts.get("applicant_type")),
                    _csv_text(facts.get("certified_date_time")),
                    _csv_text(facts.get("allowable_contract_date")),
                    _csv_text(answer.url),
                    _csv_text(str(prior_year)),
                    _csv_text("; ".join(answer.providers)),
                    _csv_text(answer.prior_cost_usd),
                    _csv_text(answer.prior_funding_records),
                    _csv_text(answer.documents),
                    _csv_text("; ".join(_document_urls(group.children))),
                    _csv_text(json.dumps(_gaps(entries), ensure_ascii=False)),
                    _csv_text(json.dumps(_detailed_conflicts(report, entries), ensure_ascii=False)),
                    _csv_text(json.dumps(answer.flags, ensure_ascii=False)),
                    _csv_text(json.dumps(_citations(report, [primary, *group.children]))),
                    _csv_text(report.status),
                    _csv_text(report.coverage.scope),
                    _csv_text(json.dumps(report.coverage.limitations, ensure_ascii=False)),
                ]
            )
        )
    return "".join(parts)


def answer_csv(report: WorkflowReport) -> str:
    """Full-file CSV over a validated report: one row per E-rate application, or the
    normal cited CSV for the other named workflows. Spreadsheet-safe cells; citations,
    gaps and flags stay on the row."""
    if not isinstance(report.recipe, Erate):
        return "".join(csv_lines(report))
    layout = _erate_layout(report)
    if not layout.groups:
        raise InvalidOptions(
            "No Form 470 application rows to export. Inspect the JSON result for details."
        )
    return _erate_csv(report, report.recipe, layout)


def detail(report: WorkflowReport, key: str) -> RowDetail:
    """Reopen the original cited rows behind one answer.

    ``key`` is an answer's primary row key or a linked evidence row key, in which case
    the whole group returns. An unknown key is refused; a linked row that attaches to no
    answer returns on its own so nothing is hidden.
    """
    status = _status(report, "a detail")
    layout = _layout(report)
    requested = key
    group = next((item for item in layout.groups if item.primary.key == key), None)
    if group is None:
        group = next(
            (item for item in layout.groups if any(child.key == key for child in item.children)),
            None,
        )
    if group is not None:
        selected = [group.primary, *group.children]
        primary_key = group.primary.key
    else:
        row = next((item for item in report.rows if item.key == key), None)
        if row is None:
            raise InvalidOptions(
                f"Unknown detail key {key!r}. Use a key from answers() rows, a linked "
                "evidence row, or the report's rows[].key."
            )
        selected = [row]
        primary_key = row.key
    rows, sources = cited_rows(report, selected)
    return RowDetail(
        status=status,
        workflow=layout.workflow,
        key=primary_key,
        requested=requested,
        rows=rows,
        sources=sources,
        coverage=report.coverage,
    )
