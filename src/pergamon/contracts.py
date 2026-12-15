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
    fetched_at: datetime
    upstream_status: int = Field(ge=100, le=599)
    license: str | None = None
    attribution: str | None = None
    cache_hit: bool = False
    parser_version: str = "1"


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


class AdapterResult(BaseModel):
    data: JsonValue
    source_urls: list[str]
    upstream_status: int = Field(default=200, ge=100, le=599)
    page: Page | None = None
    primitives: list[Primitive] = Field(default_factory=list)
    license: str | None = None
    attribution: str | None = None
    cache_ttl_seconds: int | None = Field(default=None, ge=0, le=604_800)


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


class DiscoveryResponse(BaseModel):
    providers: list[ProviderSummary]
    capabilities: list[CapabilityMatch]
    catalog: list[CatalogEntry]


class ErrorResponse(BaseModel):
    success: Literal[False] = False
    error: ErrorDetail
    request_id: str
