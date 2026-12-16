"""Bounded, typed projections of one saved workflow row for agent surfaces.

``project`` narrows one row of a :class:`~pergamon.workflow_models.WorkflowReport`
to exactly the cited fields a caller asked for: a row's identity fields, an
explicit field selection, one cited record, or one named person's
``contact.N.*`` fields with company context.  The view never upgrades a
published claim: confidence is carried through unchanged, list values such as
alternative email addresses are preserved verbatim, and conflicts stay whole so
no alternative is chosen automatically.  A projection without corroborated
evidence stays ``candidate``, so directory claims never read as verified.  A
person view shows only the matched person's fields; other people never appear,
not even in gaps, conflicts or links.  A missing row raises
:class:`~pergamon.errors.InvalidOptions`; a missing person or record inside an
existing row returns an ``unresolved`` view instead of unrelated details.  No
network access and no publisher calls.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Final, Literal

from pydantic import BaseModel, Field, JsonValue

from pergamon.errors import InvalidOptions
from pergamon.questions import Fact, Link, Row, RowKey
from pergamon.research import Record, SourceResult
from pergamon.workflow_models import WorkflowReport

__all__ = ["EvidenceField", "EvidenceView", "project"]

State = Literal["supported", "candidate", "ambiguous", "unresolved"]

_CONTACT_NAME = re.compile(r"^contact\.(\d+)\.name$")
_CONTACT_GROUP = re.compile(r"^contact\.(\d+)\.")
_IDENTITY_FIELDS: Final = ("title", "url", "headquarters", "phone", "website")
_PROVIDER_IDENTITY = re.compile(r"^[a-z0-9-]+\.(title|url|headquarters|phone|website)$")


class EvidenceField(BaseModel, extra="forbid"):
    """One cited value exactly as the report published it."""

    value: JsonValue
    source: int = Field(ge=0, description="Index into report.sources, including failures.")
    record_id: str
    path: str
    confidence: Literal["direct", "corroborated", "candidate"]
    provider: str | None = Field(default=None, description="Provider of the cited source call.")
    url: str | None = Field(default=None, description="Publisher page for the cited record.")
    fetched_at: datetime | None = None
    published_at: str | None = Field(
        default=None, description="Publish time carried by the cited record, when it has one."
    )


class EvidenceView(BaseModel, extra="forbid"):
    """A bounded projection of one report row.

    ``supported`` requires corroborated evidence, so direct facts from a single
    record keep the view at ``candidate``.  ``ambiguous`` marks a person-name
    collision or a conflict touching the judged fields; ``unresolved`` marks a
    person, record or field selection the row cannot satisfy.  State describes
    the requested target: a person view is judged on that person's own fields,
    not on company context.  ``title``, ``site`` and ``scope`` identify the row
    and the candidate window it came from; ``citations`` carries one compact
    string per source used.
    """

    state: State
    key: RowKey
    title: str | None = None
    site: str | None = None
    scope: str | None = None
    fields: dict[str, EvidenceField] = Field(default_factory=dict)
    gaps: dict[str, str] = Field(default_factory=dict)
    conflicts: dict[str, list[EvidenceField]] = Field(default_factory=dict)
    links: dict[str, Link] = Field(default_factory=dict)
    citations: list[str] = Field(default_factory=list)


def _fold_name(value: object) -> str:
    """Fold a printed name for exact comparison: case, whitespace, edge punctuation."""
    if not isinstance(value, str):
        return ""
    return " ".join(value.casefold().split()).strip(".,;:")


def _matched_groups(row: Row, wanted: str) -> list[int]:
    numbers = []
    for key, fact in row.fields.items():
        match = _CONTACT_NAME.match(key)
        if match and _fold_name(fact.value) == wanted:
            numbers.append(int(match.group(1)))
    return sorted(numbers)


def _identity_keys(row: Row) -> list[str]:
    """Company context: the row's own identity fields plus each listing's copy."""
    return [key for key in row.fields if key in _IDENTITY_FIELDS or _PROVIDER_IDENTITY.match(key)]


def _cited_field(report: WorkflowReport, fact: Fact) -> EvidenceField:
    source = report.sources[fact.source] if fact.source < len(report.sources) else None
    provenance = source.provenance if source is not None else None
    record: Record | None = None
    if source is not None:
        record = next((item for item in source.records if item.id == fact.record_id), None)
    url = record.url if record is not None and record.url else None
    if url is None and provenance is not None and provenance.source_urls:
        url = provenance.source_urls[0]
    published: str | None = None
    if record is not None:
        raw = record.facts.get("published_at")
        if isinstance(raw, (str, int)) and not isinstance(raw, bool):
            published = str(raw)
    return EvidenceField(
        value=fact.value,
        source=fact.source,
        record_id=fact.record_id,
        path=fact.path,
        confidence=fact.confidence,
        provider=source.call.provider if source is not None else None,
        url=url,
        fetched_at=provenance.fetched_at if provenance is not None else None,
        published_at=published,
    )


def _citation(source: SourceResult) -> str | None:
    provenance = source.provenance
    if provenance is None:
        return None
    label = provenance.attribution or source.call.provider
    url = provenance.source_urls[0] if provenance.source_urls else None
    fetched = provenance.fetched_at.date().isoformat()
    return f"{label}: {url} (fetched {fetched})" if url else f"{label} (fetched {fetched})"


def _row_title(report: WorkflowReport, row: Row) -> tuple[str | None, str | None]:
    fact = row.fields.get("title")
    if fact is None:
        fact = next(
            (row.fields[item] for item in sorted(row.fields) if item.endswith(".title")), None
        )
    if fact is None:
        return None, None
    value = fact.value
    if not isinstance(value, str):
        return None, None
    source = report.sources[fact.source] if fact.source < len(report.sources) else None
    site: str | None = None
    if source is not None:
        provenance = source.provenance
        site = (provenance.attribution if provenance else None) or source.call.provider
    return value, site


def _state(
    fields: dict[str, EvidenceField],
    conflicts: dict[str, list[EvidenceField]],
    *,
    person: bool,
    person_absent: bool,
    person_without_record: bool,
    collision: bool,
) -> State:
    if person_absent or person_without_record or not fields:
        return "unresolved"
    if collision:
        return "ambiguous"
    if person:
        judged = {key: item for key, item in fields.items() if key.startswith("contact.")}
        disputed = [key for key in conflicts if key.startswith("contact.")]
    else:
        judged = fields
        disputed = list(conflicts)
    projected = set(judged)
    for key in disputed:
        if key in projected or any(item.endswith("." + key) for item in projected):
            return "ambiguous"
    if any(item.confidence == "corroborated" for item in judged.values()):
        return "supported"
    return "candidate"


def project(
    report: WorkflowReport,
    key: str,
    *,
    fields: list[str] | None = None,
    person_name: str | None = None,
    record_id: str | None = None,
) -> EvidenceView:
    """Project one row of ``report`` as a bounded, cited :class:`EvidenceView`.

    ``fields`` selects exactly the requested field keys; absent requests are
    reported in ``gaps`` and never invented.  Without ``fields`` a company row
    projects only its identity fields, never the full row.  ``person_name``
    matches one printed contact name exactly after case, whitespace and edge
    punctuation folding, and projects that person's ``contact.N.*`` fields with
    company context; several printed matches are kept whole and marked
    ``ambiguous``.  ``record_id`` keeps only fields citing that record and
    composes with the other options.  A missing row raises
    :class:`InvalidOptions`; a missing person or record returns an
    ``unresolved`` view with the reason in ``gaps``.
    """
    row = next((item for item in report.rows if item.key == key), None)
    if row is None:
        raise InvalidOptions(f"No row {key!r} in this report.")
    requested: list[str] = []
    if fields is not None:
        requested = [name.strip() for name in fields]
        if not requested or any(not name for name in requested):
            raise InvalidOptions("Request at least one non-blank field name.")
    wanted = _fold_name(person_name) if person_name is not None else ""
    if person_name is not None and not wanted:
        raise InvalidOptions("Provide a person name.")
    if record_id is not None and not record_id.strip():
        raise InvalidOptions("Provide a record id.")
    matched = _matched_groups(row, wanted) if person_name is not None else []

    if record_id and len(matched) > 1:
        matched = [n for n in matched if row.fields[f"contact.{n}.name"].record_id == record_id]
    allowed: set[str]
    if person_name is None and record_id and not requested:
        allowed = {key for key, cell in row.fields.items() if cell.record_id == record_id}
    elif person_name is None:
        allowed = set(_identity_keys(row)) if not requested else set(requested)
    else:
        allowed = set(_identity_keys(row))
        for number in matched:
            allowed.update(item for item in row.fields if item.startswith(f"contact.{number}."))
        if requested:
            allowed &= set(requested)

    projected: dict[str, Fact] = {}
    for field_key, fact in row.fields.items():
        if field_key in allowed and (record_id is None or fact.record_id == record_id):
            projected[field_key] = fact

    person_without_record = bool(matched) and not any(
        item.startswith("contact.") for item in projected
    )
    gaps: dict[str, str] = {
        name: "Requested field is not present in this row."
        for name in requested
        if name not in projected
    }
    if person_name is not None and not matched:
        gaps["person"] = "No contact in this row matches the requested person name."
    elif len(matched) > 1:
        gaps["person"] = (
            f"{len(matched)} contacts in this row share this name; review each before use."
        )
    elif person_without_record:
        gaps["person"] = "The matched contact's fields do not cite this record."
    if record_id is not None and not projected:
        gaps["record"] = f"No projected field cites record {record_id}."

    view_fields = {item: _cited_field(report, fact) for item, fact in projected.items()}
    groups = {
        int(match.group(1))
        for item in projected
        if (match := _CONTACT_GROUP.match(item)) is not None
    }
    gaps.update(
        {
            key: reason
            for key, reason in row.gaps.items()
            if (match := _CONTACT_GROUP.match(key)) is None or int(match.group(1)) in groups
        }
    )
    conflicts = {
        key: [_cited_field(report, fact) for fact in facts]
        for key, facts in row.conflicts.items()
        if (match := _CONTACT_GROUP.match(key)) is None or int(match.group(1)) in groups
    }
    links = {name: link for name, link in row.links.items() if set(link.fields) <= set(projected)}

    used = {fact.source for fact in projected.values()}
    for facts in conflicts.values():
        used.update(fact.source for fact in facts)
    citations = []
    for index in sorted(used):
        if index < len(report.sources):
            text = _citation(report.sources[index])
            if text is not None:
                citations.append(text)

    title, site = _row_title(report, row)
    return EvidenceView(
        state=_state(
            view_fields,
            conflicts,
            person=person_name is not None,
            person_absent=person_name is not None and not matched,
            person_without_record=person_without_record,
            collision=len(matched) > 1,
        ),
        key=row.key,
        title=title,
        site=site,
        scope=report.coverage.scope,
        fields=view_fields,
        gaps=gaps,
        conflicts=conflicts,
        links=links,
        citations=citations,
    )
