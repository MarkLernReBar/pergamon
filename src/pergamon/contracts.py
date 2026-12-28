from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from pergamon.catalog import CatalogEntry
from pergamon.errors import PergamonError
from pergamon.operation_checks import OperationCheck
from pergamon.primitives import Primitive


class Page(BaseModel):
    next_cursor: str | None = None
    total: int | None = Field(default=None, ge=0)


class SourceProvenance(BaseModel):
    source_urls: list[str]
    fetched_at: datetime = Field(
        description="When the publisher was read, also when it said that it has no such record. A "
        "cache hit or a failed attempt never moves it. An answer from held data has the time of "
        "an earlier read. A list that Pergamon itself keeps, and an answer that only says that "
        "the publisher could not be read, have the time of the answer."
    )
    upstream_status: int = Field(ge=100, le=599)
    license: str | None = None
    attribution: str | None = None
    cache_hit: bool = False
    parser_version: str = "1"
    oldest_read_at: datetime | None = Field(
        default=None,
        description="Set when a file that was read earlier and held in memory helped to answer. "
        "The time of the oldest such read.",
    )
    failed_reads: int = Field(
        default=0,
        ge=0,
        description="Reads of this answer that failed and that no other address made good. Above 0 "
        "means that something is missing. More reads than this can have failed. The same call can "
        "bring more once the publisher is back, unless retry_helps is false.",
    )
    retry_helps: bool = Field(
        default=True,
        description="False when the same call cannot bring the part that is missing from a partial "
        "answer. It needs a setting, a key that the publisher accepts, a network that lets the "
        "host through or another call. The note says which.",
    )
    check_settings: list[str] | None = Field(
        default=None,
        description="A publisher answered 401 or 403 to a call with the key or token in these "
        "settings. Check them before you ask again. The key can also be right and have no access "
        "to one table. An answer can be whole all the same, when another table gave it.",
    )


class CapabilityDescriptor(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str
    summary: str
    input_model: type[BaseModel]

    def as_schema(self) -> dict[str, JsonValue]:
        return {
            "id": self.id,
            "summary": self.summary,
            "input_schema": self.input_model.model_json_schema(),
        }


class ProviderDescriptor(BaseModel):
    id: str
    name: str
    description: str
    homepage: str
    license: str | None = None
    attribution: str | None = None
    capabilities: tuple[CapabilityDescriptor, ...]


class ProviderSummary(BaseModel):
    id: str
    name: str
    description: str
    homepage: str
    category: str | None = None
    license: str | None
    attribution: str | None
    capabilities: list[str]


class ProviderDetail(ProviderSummary):
    capability_schemas: list[dict[str, JsonValue]]


class ProviderListResponse(BaseModel):
    providers: list[ProviderSummary]


class CapabilityListResponse(BaseModel):
    provider: str
    capabilities: list[dict[str, JsonValue]]


class ExecuteRequest(BaseModel):
    provider: str = Field(min_length=1, max_length=120, pattern=r"^[a-z0-9][a-z0-9-]*$")
    capability: str = Field(min_length=1, max_length=160, pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    options: dict[str, JsonValue] = Field(default_factory=dict)
    cache_ttl_seconds: int | None = Field(default=None, ge=0, le=604_800)


class ProviderExecuteRequest(BaseModel):
    capability: str = Field(min_length=1, max_length=160, pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    options: dict[str, JsonValue] = Field(default_factory=dict)
    cache_ttl_seconds: int | None = Field(default=None, ge=0, le=604_800)


class ExecuteResponse(BaseModel):
    success: Literal[True] = True
    provider: str
    capability: str
    data: JsonValue
    primitives: list[Primitive] = Field(default_factory=list)
    provenance: SourceProvenance
    page: Page | None = None
    partial: bool = Field(
        default=False,
        description="A part that this answer needs could not be read now. It is true whenever "
        "failed_reads is above 0. What is here is good. What is missing is unknown, not absent. "
        "The same call can complete it later, unless provenance.retry_helps is false.",
    )


class AdapterResult(BaseModel):
    data: JsonValue
    source_urls: list[str]
    upstream_status: int = Field(default=200, ge=100, le=599)
    page: Page | None = None
    primitives: list[Primitive] = Field(default_factory=list)
    license: str | None = None
    attribution: str | None = None
    cache_ttl_seconds: int | None = Field(
        default=None,
        ge=0,
        le=604_800,
        description="How long the answer stays good. A caller can ask for another time. With 0 it "
        "is never kept, whatever the caller asks.",
    )
    partial: bool = Field(
        default=False,
        description="A source that this answer needs could not be read now. Never kept.",
    )
    retry_helps: bool = Field(
        default=True,
        description="Set it to False beside partial when the missing part needs a setting or "
        "another call. A note of the answer must say which. Set it to True beside partial only "
        "when the same call can bring a part. The gateway keeps that. If it is not set, the "
        "gateway makes it False when a key was answered with 401 or 403 or this network refused "
        "a host, and nothing else failed that can pass.",
    )


class ErrorDetail(BaseModel):
    code: str
    message: str
    retryable: bool = False
    upstream_status: int | None = None
    details: JsonValue | None = None
    retry_after_seconds: int | None = Field(default=None, ge=0)

    @classmethod
    def from_exception(cls, error: PergamonError) -> ErrorDetail:
        wait = error.headers.get("Retry-After")
        return cls(
            code=error.code,
            message=error.message,
            retryable=error.retryable,
            upstream_status=error.upstream_status,
            details=error.details,
            retry_after_seconds=int(wait) if wait and wait.isdecimal() else None,
        )


class BatchExecuteRequest(BaseModel):
    calls: list[ExecuteRequest] = Field(min_length=1, max_length=20)


class BatchItem(BaseModel):
    index: int = Field(ge=0)
    success: bool
    response: ExecuteResponse | None = None
    error: ErrorDetail | None = None


class BatchExecuteResponse(BaseModel):
    items: list[BatchItem]


class CapabilityMatch(BaseModel):
    provider: str
    capability: str
    summary: str
    input_schema: dict[str, JsonValue]
    configuration_error: str | None = Field(
        default=None, description="Local prerequisite for this tool. Absence does not prove uptime."
    )
    check: OperationCheck | None = Field(
        default=None,
        description="Latest published sample. A past result cannot establish current availability.",
    )

    def as_schema(self) -> dict[str, JsonValue]:
        return {
            "id": self.capability,
            **self.model_dump(mode="json", exclude={"provider", "capability"}, exclude_none=True),
        }


class NotCoveredMatch(BaseModel):
    """The honest answer to a question about a fact that no source of Pergamon holds."""

    kind: Literal["not_covered"] = "not_covered"
    fact: str
    source: str = Field(description="Who holds the fact, or why nobody publishes it")
    instead: list[str] = Field(
        default_factory=list, description="provider:capability that gives something near"
    )
    help: str | None = Field(default=None, description="What those tools can tell you")
    provider: None = Field(default=None, description="Always null. There is nothing to run.")
    capability: None = None


class DiscoveryResponse(BaseModel):
    providers: list[ProviderSummary]
    not_covered: list[NotCoveredMatch] = Field(
        default_factory=list, description="Facts in the question that no source holds"
    )
    capabilities: list[CapabilityMatch]
    catalog: list[CatalogEntry]


class ErrorResponse(BaseModel):
    success: Literal[False] = False
    error: ErrorDetail
    request_id: str
