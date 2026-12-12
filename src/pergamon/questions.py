"""Public question and table contracts shared by all opt-in clients."""

from __future__ import annotations

from itertools import chain
from typing import Annotated, Literal

from pydantic import BaseModel, Field, JsonValue, StringConstraints, model_validator

from pergamon.research import RecordCall, SourceResult

Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Digest = Annotated[str, StringConstraints(pattern="^[a-f0-9]{64}$")]
RowKey = Annotated[str, StringConstraints(min_length=1, max_length=1000)]


class Snapshot(BaseModel, extra="forbid"):
    query_hash: Digest
    entries: dict[RowKey, Digest] = Field(max_length=1000)
    exhaustive: bool


class AskRequest(BaseModel, extra="forbid"):
    question: Question
    limit: int | None = Field(
        default=None,
        ge=1,
        le=200,
        description="Rows per window. Defaults to 10 for lookups or 200 for cohorts.",
    )
    max_calls: int = Field(default=20, ge=1, le=60)
    preview: bool = False
    fresh: bool = False
    previous: Snapshot | None = None


class Fact(BaseModel, extra="forbid"):
    value: JsonValue
    source: int = Field(ge=0, description="Index into sources, including failures")
    record_id: str
    path: str = Field(min_length=1, description="Field in the cited compact record")
    confidence: Literal["direct", "corroborated", "candidate"] = "direct"


class Link(BaseModel, extra="forbid"):
    """An identity decision, citing fields in this row from both records."""

    status: Literal["match", "unresolved", "different"]
    reason: str = Field(min_length=1)
    fields: list[str] = Field(min_length=2)


class Row(BaseModel, extra="forbid"):
    key: RowKey
    fields: dict[str, Fact] = Field(min_length=1)
    gaps: dict[str, str] = Field(default_factory=dict)
    conflicts: dict[str, list[Fact]] = Field(default_factory=dict)
    links: dict[str, Link] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_links(self) -> Row:
        for link in self.links.values():
            if any(key not in self.fields for key in link.fields):
                raise ValueError("An identity decision refers to a missing field")
            records = {(self.fields[k].source, self.fields[k].record_id) for k in link.fields}
            if len(records) < 2:
                raise ValueError("An identity decision needs two records")
        return self


class Changes(BaseModel, extra="forbid"):
    added: list[str]
    changed: list[str]
    removed: list[str]
    unobserved: list[str] = Field(description="Missing from an incomplete or bounded window")
    unchanged: int


class Investigation(BaseModel, extra="forbid"):
    """Counts for a research step over the returned cohort, including unknowns."""

    universe: str = Field(min_length=1)
    considered: int = Field(ge=0)
    checked: int = Field(ge=0)
    verified: int = Field(ge=0)

    @model_validator(mode="after")
    def check_counts(self) -> Investigation:
        if not self.verified <= self.checked <= self.considered:
            raise ValueError("Impossible research step counts")
        return self


class Coverage(BaseModel, extra="forbid"):
    scope: str
    exhaustive: bool = False
    total: int | None = None
    limitations: list[str] = Field(default_factory=list)
    investigations: dict[str, Investigation] = Field(default_factory=dict)


class Report(BaseModel, extra="forbid"):
    status: Literal["complete", "partial", "failed", "empty", "clarify", "unsupported", "preview"]
    question: str
    guidance: str
    recipe: AskRequest
    calls: list[RecordCall] = Field(default_factory=list)
    alternatives: list[RecordCall] = Field(default_factory=list)
    sources: list[SourceResult] = Field(default_factory=list)
    rows: list[Row] = Field(default_factory=list)
    coverage: Coverage
    snapshot: Snapshot | None = None
    changes: Changes | None = None

    @model_validator(mode="after")
    def evidence_required(self) -> Report:
        if (self.status in ("complete", "partial")) != bool(self.rows):
            raise ValueError("Only completed or partial research can include result rows")
        if len({r.key for r in self.rows}) != len(self.rows):
            raise ValueError("Duplicate row identity")
        if self.status in ("clarify", "unsupported", "preview") and self.sources:
            raise ValueError("An offline response cannot contain live sources")
        self._verify_fields()
        return self

    def _verify_fields(self) -> None:
        records = {
            (i, r.id): r.model_dump(mode="json", exclude_none=True)
            for i, source in enumerate(self.sources)
            if source.status == "ok"
            and source.provenance
            and source.provenance.source_urls
            and 200 <= source.provenance.upstream_status < 300
            for r in source.records
        }
        for row in self.rows:
            for cell in chain(row.fields.values(), *row.conflicts.values()):
                record = records.get((cell.source, cell.record_id))
                if (
                    record is None
                    or not cell.path.startswith(("facts.", "identifiers."))
                    and cell.path not in {"id", "kind", "title", "url", "identifiers"}
                ):
                    raise ValueError("Missing record or unsupported reference")
                group, _, path = cell.path.partition(".")
                value = record.get(group)
                if path:
                    value = value.get(path) if isinstance(value, dict) else None
                if value is None or type(value) is not type(cell.value) or value != cell.value:
                    raise ValueError("Returned value disagrees with the cited record")
