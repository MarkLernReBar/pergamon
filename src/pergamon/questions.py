"""Public question and table contracts shared by all opt-in clients."""

from __future__ import annotations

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
    limit: int = Field(default=10, ge=1, le=200)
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


class Row(BaseModel, extra="forbid"):
    key: RowKey
    fields: dict[str, Fact] = Field(min_length=1)
    gaps: dict[str, str] = Field(default_factory=dict)
    conflicts: dict[str, list[Fact]] = Field(default_factory=dict)


class Changes(BaseModel, extra="forbid"):
    added: list[str]
    changed: list[str]
    removed: list[str]
    unobserved: list[str] = Field(description="Missing from an incomplete or bounded window")
    unchanged: int


class Coverage(BaseModel, extra="forbid"):
    scope: str
    exhaustive: bool = False
    total: int | None = None
    limitations: list[str] = Field(default_factory=list)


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
        return self
