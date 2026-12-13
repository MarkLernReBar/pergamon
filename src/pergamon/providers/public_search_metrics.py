"""Rank pages on one official public site search index (GOV.UK Search API)."""

from __future__ import annotations

from pydantic import BaseModel, Field, JsonValue, ValidationError

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import parse_datetime, primitive_id
from pergamon.primitives import Document
from pergamon.providers.base import SourceAdapter

_HOST = "www.gov.uk"
_ROOT = f"https://{_HOST}"
_LICENSE = "Open Government Licence v3.0 (GOV.UK content; logos and crests are excluded)"
_LIMITATIONS = (
    "Rank and es_score describe how GOV.UK's own index orders pages for this query today. "
    "The score is not comparable across queries. total is the number of matching GOV.UK "
    "documents, a supply measure. GOV.UK publishes no query volumes, so this is not demand."
)


class GovUkSearchOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(min_length=1, max_length=200)
    count: int = Field(default=10, ge=1, le=50)
    start: int = Field(default=0, ge=0, le=10_000)
    organisation: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9][a-z0-9-]{0,99}$",
        description="Organisation slug, e.g. department-for-work-pensions",
    )


class _Organisation(BaseModel):
    title: str | None = None
    slug: str | None = None


class _Hit(BaseModel):
    title: str = Field(min_length=1)
    link: str = Field(min_length=1)
    description: str | None = None
    format: str | None = None
    es_score: float | None = None
    public_timestamp: str | None = None
    organisations: list[_Organisation] = Field(default_factory=list)

    def url(self) -> str:
        return f"{_ROOT}{self.link}" if self.link.startswith("/") else self.link


class _Search(BaseModel):
    results: list[_Hit]
    total: int = Field(ge=0)
    start: int = Field(ge=0)
    suggested_queries: list[str] = Field(default_factory=list)


class GovUkSearchAdapter(SourceAdapter):
    provider_id = "govuk-search"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="GOV.UK Search",
            description=(
                "Official GOV.UK Search API. Returns the pages GOV.UK ranks for a query, with "
                "rank, relevance score, format, owning organisation and the number of matches."
            ),
            homepage="https://docs.publishing.service.gov.uk/repos/search-api.html",
            license=_LICENSE,
            attribution="Contains public sector information licensed under the Open Government "
            "Licence v3.0. GOV.UK, Government Digital Service.",
            capabilities=(
                CapabilityDescriptor(
                    id="pages.rank",
                    summary="Rank GOV.UK pages for a query. Search visibility, not query demand.",
                    input_model=GovUkSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"pages.rank"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "pages.rank" or not isinstance(options, GovUkSearchOptions):
            raise UpstreamError(f"Unsupported GOV.UK Search request: {capability_id}")
        params: dict[str, str | int] = {
            "q": options.query,
            "count": options.count,
            "start": options.start,
        }
        if options.organisation:
            params["filter_organisations"] = options.organisation
        result = await self._http.get(
            f"{_ROOT}/api/search.json", allowed_hosts=(_HOST,), params=params
        )
        ensure_success(result, provider=self.provider_id)
        try:
            body = _Search.model_validate(result.json())
        except ValidationError:
            raise UpstreamError("Invalid GOV.UK Search response") from None
        if body.start != options.start:
            raise UpstreamError("GOV.UK Search did not confirm the requested offset")
        records: list[JsonValue] = [
            {
                "rank": options.start + index + 1,
                "title": hit.title,
                "url": hit.url(),
                "description": hit.description,
                "format": hit.format,
                "es_score": hit.es_score,
                "public_timestamp": hit.public_timestamp,
                "organisations": [o.title for o in hit.organisations if o.title],
            }
            for index, hit in enumerate(body.results)
        ]
        consumed = options.start + len(records)
        return AdapterResult(
            data={
                "query": options.query,
                "organisation": options.organisation,
                "total": body.total,
                "records": records,
                "suggested_queries": list(body.suggested_queries),
                "limitations": _LIMITATIONS,
            },
            primitives=[
                Document(
                    id=primitive_id(self.provider_id, hit.url()),
                    provider=self.provider_id,
                    title=hit.title,
                    url=hit.url(),
                    summary=hit.description,
                    published_at=parse_datetime(hit.public_timestamp),
                    document_type=hit.format,
                    attributes=record,
                )
                for hit, record in zip(body.results, records, strict=True)
                if isinstance(record, dict)
            ],
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(consumed) if records and consumed < body.total else None,
                total=body.total,
            ),
            license=_LICENSE,
        )
