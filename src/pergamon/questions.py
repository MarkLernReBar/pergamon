"""Public question and table contracts shared by all opt-in clients."""

from __future__ import annotations

from collections import defaultdict
from itertools import chain
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, JsonValue, StringConstraints, model_validator

from pergamon.research import RecordCall, SourceResult

Question = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Digest = Annotated[str, StringConstraints(pattern="^[a-f0-9]{64}$")]
RowKey = Annotated[str, StringConstraints(min_length=1, max_length=1000)]


class Snapshot(BaseModel, extra="forbid"):
    query_hash: Digest
    entries: dict[RowKey, Digest] = Field(max_length=1000)
    exhaustive: bool = Field(
        description="True only if a missing comparison row can be treated as removed."
    )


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


def _equal(left: JsonValue, right: JsonValue) -> bool:
    """Compare JSON fields without allowing True or False to stand in for numbers."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_equal(v, right[k]) for k, v in left.items())
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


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
    unchecked_keys: list[RowKey] | None = Field(
        default=None, description="Row keys without a successful check in this investigation."
    )

    @model_validator(mode="after")
    def check_counts(self) -> Investigation:
        if not self.verified <= self.checked <= self.considered:
            raise ValueError("Impossible research step counts")
        if self.unchecked_keys is not None and (
            len(self.unchecked_keys) != self.considered - self.checked
            or len(set(self.unchecked_keys)) != len(self.unchecked_keys)
        ):
            raise ValueError("Unchecked keys must uniquely account for unchecked rows")
        return self


class Coverage(BaseModel, extra="forbid"):
    scope: str
    possible_providers: list[
        Annotated[str, StringConstraints(max_length=120, pattern=r"^[a-z0-9][a-z0-9-]*$")]
    ] | None = Field(
        default=None,
        description="Provider IDs allowed for this question, including conditional follow-ups "
        "and fallbacks. See sources for actual calls. Older saved reports may omit this list.",
    )
    exhaustive: bool = Field(
        default=False,
        description="Whether the base result covers the stated scope. Check each investigation "
        "separately for follow-up coverage.",
    )
    total: int | None = None
    limitations: list[str] = Field(default_factory=list)
    investigations: dict[str, Investigation] = Field(default_factory=dict)


class CitedTable(BaseModel, extra="forbid"):
    status: Literal["complete", "partial", "failed", "empty", "clarify", "unsupported", "preview"]
    guidance: str
    calls: list[RecordCall] = Field(
        default_factory=list, description="Starting plan only. Count sources for actual calls."
    )
    alternatives: list[RecordCall] = Field(default_factory=list)
    sources: list[SourceResult] = Field(
        default_factory=list,
        description="One entry per logical call, including failures, retries and cache hits.",
    )
    rows: list[Row] = Field(default_factory=list)
    coverage: Coverage
    snapshot: Snapshot | None = None
    changes: Changes | None = None

    @model_validator(mode="after")
    def evidence_required(self) -> Self:
        if (self.status in ("complete", "partial")) != bool(self.rows):
            raise ValueError("Only completed or partial research can include result rows")
        if len({r.key for r in self.rows}) != len(self.rows):
            raise ValueError("Duplicate row identity")
        if self.status in ("clarify", "unsupported", "preview") and self.sources:
            raise ValueError("An offline response cannot contain live sources")
        if self.coverage.possible_providers is not None:
            allowed = set(self.coverage.possible_providers)
            if any(s.call.provider not in allowed for s in self.sources):
                raise ValueError("A source is outside the declared provider list")
        self._verify_fields()
        return self

    def _verify_fields(self) -> None:
        records: defaultdict[tuple[int, str], list[dict[str, JsonValue]]] = defaultdict(list)
        for index, source in enumerate(self.sources):
            p = source.provenance
            if source.status == "ok" and p and p.source_urls and 200 <= p.upstream_status < 300:
                for record in source.records:
                    records[index, record.id].append(
                        record.model_dump(mode="json", exclude_none=True)
                    )
        for row in self.rows:
            for cell in chain(row.fields.values(), *row.conflicts.values()):
                candidates = records.get((cell.source, cell.record_id))
                group, dot, field = cell.path.partition(".")
                if dot:
                    valid = group in {"facts", "identifiers"} and bool(field)
                else:
                    valid = group in {"id", "kind", "title", "url", "identifiers"}
                if not candidates or not valid:
                    raise ValueError("Missing record or unsupported reference")
                # A repeated record ID must agree on the cited field in every occurrence.
                for candidate in candidates:
                    value = candidate.get(group)
                    if field:
                        value = value.get(field) if isinstance(value, dict) else None
                    if value is None or not _equal(value, cell.value):
                        raise ValueError("Returned value disagrees with the cited record")


class Report(CitedTable):
    question: str
    recipe: AskRequest

    @model_validator(mode="after")
    def same_question(self) -> Self:
        if self.question != self.recipe.question:
            raise ValueError("Recipe question differs from the report")
        return self
