"""Rules return typed intentions. Network I/O belongs to the research runner."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.research import RecordCall


class Route(BaseModel, extra="forbid"):
    calls: list[RecordCall] = Field(default_factory=list)
    alternatives: list[RecordCall] = Field(default_factory=list)
    clarify: str | None = None
    unsupported: str | None = None
    kind: Literal[
        "lookup",
        "weather",
        "company",
        "licenses",
        "contractors",
        "jobs",
        "awards",
        "papers",
        "dataset",
        "related",
        "detail",
    ] = "lookup"
    subject: str | None = None
    scope: str = "Matching public records"
    unique: bool = False
    limit: int | None = Field(default=None, ge=1, le=200)

    @model_validator(mode="after")
    def one_outcome(self) -> Route:
        if sum(bool(v) for v in (self.calls, self.clarify, self.unsupported)) != 1:
            raise ValueError("Choose executable calls, missing input, or unsupported")
        return self


def call(provider: str, capability: str, **options: JsonValue) -> RecordCall:
    return RecordCall(provider=provider, capability=capability, options=options)
