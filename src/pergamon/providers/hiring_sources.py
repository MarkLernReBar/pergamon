"""Cross-company hiring and contract-opportunity sources.

Every capability here is a genuine upstream search: the keyword/tag/filter is sent to
the provider and applied there. Where a provider cannot query, the payload says so
(``filter`` and ``limitations`` keys) instead of implying server-side filtering.

Per-page limits are upstream caps, not local preferences: Contracts Finder returns at
most ``maxHits`` records per request, RemoteOK publishes one recent-postings feed,
Jobicy and World Bank cap page size, and TED pages through search hits.
"""

from __future__ import annotations

from datetime import UTC, datetime
from html import unescape
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import parse_datetime, string_value, strip_html, text_value
from pergamon.primitives import Document, JobPosting, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.buyer_contacts import (
    BUYER_CONTACTS_CAPABILITY,
    BUYER_CONTACTS_CAPABILITY_ID,
    BuyerContactsOptions,
    lookup_buyer_contacts,
    published_notice_id,
)
from pergamon.providers.utils import as_list, as_object, optional_int

JOBICY_HOSTS = ("jobicy.com",)
REMOTEOK_HOSTS = ("remoteok.com",)
CONTRACTS_FINDER_HOSTS = ("www.contractsfinder.service.gov.uk",)
TED_HOSTS = ("api.ted.europa.eu",)
WORLDBANK_HOSTS = ("search.worldbank.org",)

SUMMARY_CHARS_MAX = 500
CONTRACTS_FINDER_PAGE_LIMIT = 20
TED_FIELDS = [
    "publication-number",
    "title-lot",
    "title-proc",
    "notice-title",
    "buyer-name",
    "buyer-country",
    "publication-date",
    "notice-type",
    "classification-cpv",
    "deadline-date-lot",
    "deadline-receipt-tender-date-lot",
    "estimated-value-lot",
    "links",
]


def _summary(value: JsonValue | None) -> str | None:
    text = strip_html(unescape(text_value(value) or ""))
    if text is None:
        return None
    return text[:SUMMARY_CHARS_MAX]


def _wb_date(value: str | None) -> str | None:
    """World Bank ``noticedate`` is ``10-Dec-2026``."""
    if value is None:
        return None
    try:
        return datetime.strptime(value.strip(), "%d-%b-%Y").replace(tzinfo=UTC).isoformat()
    except ValueError:
        return value


def _iso(value: JsonValue | None) -> str | None:
    parsed = parse_datetime(value)
    return parsed.isoformat() if parsed else None


def _plain_date(value: JsonValue | None) -> datetime | None:
    """TED dates arrive as ``2026-12-01+01:00``: a date with an offset but no time."""
    text = text_value(value)
    if text is None:
        return None
    try:
        return datetime.fromisoformat(text[:10]).replace(tzinfo=UTC)
    except ValueError:
        return parse_datetime(value)


def _first_language(value: JsonValue | None) -> str | None:
    """TED multilingual fields are ``{lang: text}`` or ``{lang: [text, ...]}``."""
    if isinstance(value, dict):
        for language in ("eng", "en", "MUL"):
            found = _first_language(value.get(language))
            if found:
                return found
        for texts in value.values():
            found = _first_language(texts)
            if found:
                return found
        return None
    if isinstance(value, list):
        for text in value:
            cleaned = text_value(text)
            if cleaned:
                return cleaned
        return None
    return text_value(value)


def _text_list(value: JsonValue | None) -> list[str]:
    if not isinstance(value, list):
        return []
    return [text for text in (text_value(entry) for entry in value) if text]


def _json_strings(values: list[str]) -> JsonValue:
    """A list of strings is a JSON value, but mypy needs the widening."""
    return cast(JsonValue, values)


def _list_of(value: JsonValue | None) -> list[JsonValue]:
    """Optional arrays: absent is empty, wrong shape is an upstream error."""
    if value is None:
        return []
    return as_list(value, context="upstream array")


def _int_from(value: JsonValue | None) -> int | None:
    """Some sources return counts as strings."""
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return optional_int(value)


def _first_link(value: JsonValue | None) -> str | None:
    if not isinstance(value, dict):
        return None
    for family in ("xml", "pdf", "html"):
        group = value.get(family)
        if isinstance(group, dict):
            for language in ("MUL", "ENG", "EN"):
                url = text_value(group.get(language))
                if url:
                    return url
            for url_value in group.values():
                url = text_value(url_value)
                if url:
                    return url
    return None


class JobicySearchOptions(BaseModel, extra="forbid"):
    tag: str | None = Field(default=None, pattern=r"^[a-z0-9+#.\-]{1,40}$")
    geo: str | None = Field(default=None, pattern=r"^[a-z0-9 ,\-]{1,60}$")
    industry: str | None = Field(default=None, pattern=r"^[a-z0-9 ,\-]{1,60}$")
    count: int = Field(default=10, ge=1, le=50)
    cursor: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_\-=]{1,600}$")


class RemoteOKSearchOptions(BaseModel, extra="forbid"):
    tag: str | None = Field(default=None, pattern=r"^[a-z0-9+#.\-]{1,40}$")
    limit: int = Field(default=20, ge=1, le=50)


class ContractsFinderSearchOptions(BaseModel, extra="forbid"):
    keyword: str | None = Field(default=None, min_length=2, max_length=200)
    notice_type: Literal["Contract", "Pipeline", "PreProcurement"] = "Contract"
    status: Literal["Open", "Awarded", "Closed"] | None = None
    size: int = Field(default=10, ge=1, le=CONTRACTS_FINDER_PAGE_LIMIT)


class TedSearchOptions(BaseModel, extra="forbid"):
    keywords: str = Field(min_length=1, max_length=200)
    published_after: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    cpv: str | None = Field(default=None, pattern=r"^\d{2,8}$")
    limit: int = Field(default=10, ge=1, le=20)
    page: int = Field(default=1, ge=1, le=20)


class WorldBankProcurementOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=200)
    rows: int = Field(default=10, ge=1, le=25)
    offset: int = Field(default=0, ge=0, le=1_000)


def _job_posting(
    provider: str,
    *,
    upstream_id: str,
    title: str,
    organization: str | None,
    url: str | None,
    location: str | None,
    employment_type: str | None,
    posted_at: JsonValue | None,
    valid_through: JsonValue | None,
    description: JsonValue | None,
    attributes: dict[str, JsonValue],
) -> JobPosting:
    return JobPosting(
        id=f"{provider}:{upstream_id}",
        provider=provider,
        title=title,
        organization=organization,
        url=url,
        locations=[location] if location else [],
        employment_type=employment_type,
        workplace_type="remote",
        labels=[
            v
            for v in _list_of(attributes.get("tags") or attributes.get("job_industry"))
            if isinstance(v, str)
        ],
        posted_at=parse_datetime(posted_at),
        valid_through=parse_datetime(valid_through),
        description=strip_html(unescape(text_value(description) or "")) or None,
        attributes=attributes,
    )


def _notice_document(
    provider: str,
    *,
    upstream_id: str,
    title: str,
    url: str | None,
    document_type: str | None,
    published_at: datetime | None,
    summary: str | None,
    attributes: dict[str, JsonValue],
) -> Document:
    return Document(
        id=f"{provider}:{upstream_id}",
        provider=provider,
        title=title,
        url=url,
        document_type=document_type,
        published_at=published_at,
        summary=summary,
        attributes=attributes,
    )


class JobicyAdapter(SourceAdapter):
    provider_id = "jobicy"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Jobicy remote jobs",
            description=(
                "Search Jobicy's remote job listings by tag, geography, and industry. "
                "Filters are applied upstream; count caps a page and cursor pages further."
            ),
            homepage="https://jobicy.com",
            license="Jobicy API public feed; credit Jobicy with a direct link to the source",
            attribution="Jobicy",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.search",
                    summary="Search remote job listings by tag, geo, and industry.",
                    input_model=JobicySearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"jobs.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "jobs.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(JobicySearchOptions, options)
        params: dict[str, str | int] = {"count": search.count}
        for key, value in (
            ("tag", search.tag),
            ("geo", search.geo),
            ("industry", search.industry),
            ("cursor", search.cursor),
        ):
            if value:
                params[key] = value
        result = await self._http.get(
            "https://jobicy.com/api/v2/remote-jobs",
            allowed_hosts=JOBICY_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Jobicy response")
        jobs = as_list(payload.get("jobs"), context="Jobicy jobs")
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for item in jobs:
            job = as_object(item, context="Jobicy job")
            upstream_id = string_value(job.get("id")) or text_value(job.get("jobSlug"))
            title = text_value(job.get("jobTitle"))
            if upstream_id is None or title is None:
                raise UpstreamError("Jobicy job is missing an id or title")
            organization = text_value(job.get("companyName"))
            url = text_value(job.get("url"))
            location = text_value(job.get("jobGeo"))
            job_type = ", ".join(text_value(entry) or "" for entry in _list_of(job.get("jobType")))
            industries = _list_of(job.get("jobIndustry"))
            records.append(
                {
                    "id": f"{self.provider_id}:{upstream_id}",
                    "upstream_id": upstream_id,
                    "title": title,
                    "organization": organization,
                    "url": url,
                    "location": location,
                    "published_at": _iso(job.get("pubDate")),
                    "expires_at": _iso(job.get("expiryDate")),
                    "employment_type": job_type or None,
                    "labels": _json_strings([string_value(v) or "" for v in industries]),
                    "summary": _summary(job.get("jobExcerpt")),
                }
            )
            primitives.append(
                _job_posting(
                    self.provider_id,
                    upstream_id=upstream_id,
                    title=title,
                    organization=organization,
                    url=url,
                    location=location,
                    employment_type=job_type or None,
                    posted_at=job.get("pubDate"),
                    valid_through=job.get("expiryDate"),
                    description=job.get("jobDescription") or job.get("jobExcerpt"),
                    attributes={
                        "job_industry": _json_strings([string_value(v) or "" for v in industries]),
                        "job_level": job.get("jobLevel"),
                    },
                )
            )
        return AdapterResult(
            data={
                "filters": {key: value for key, value in params.items() if key != "count"},
                "total": None,
                "count": len(records),
                "records": records,
                "next_cursor": text_value(payload.get("nextCursor")),
                "limitations": (
                    "Jobicy reports only the size of the page it returns; next_cursor pages "
                    "further through the same filters."
                ),
                "summary_chars_max": SUMMARY_CHARS_MAX,
            },
            source_urls=[result.url],
            page=Page(next_cursor=text_value(payload.get("nextCursor"))),
            primitives=primitives,
            attribution="Jobicy",
        )


class RemoteOKAdapter(SourceAdapter):
    provider_id = "remoteok"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Remote OK jobs",
            description=(
                "Read Remote OK remote job postings, optionally filtered to one tag upstream. "
                "Without a tag the feed is Remote OK's recent postings, truncated to limit locally."
            ),
            homepage="https://remoteok.com",
            license="Remote OK API terms: link back to the posting and credit Remote OK as source",
            attribution="Remote OK",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.search",
                    summary="List Remote OK postings for one tag, or the recent feed.",
                    input_model=RemoteOKSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"jobs.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "jobs.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(RemoteOKSearchOptions, options)
        params: dict[str, str] | None = {"tags": search.tag} if search.tag else None
        result = await self._http.get(
            "https://remoteok.com/api",
            allowed_hosts=REMOTEOK_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_list(result.json(), context="Remote OK feed")
        legal_notice: str | None = None
        postings: list[dict[str, JsonValue]] = []
        for entry in payload:
            record = as_object(entry, context="Remote OK entry")
            if "id" not in record:
                if "legal" not in record:
                    raise UpstreamError("Remote OK sent an entry that is not a posting or notice")
                legal_notice = legal_notice or text_value(record.get("legal"))
                continue
            postings.append(record)
        filtered = bool(search.tag)
        selected = postings[: search.limit]
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for post in selected:
            upstream_id = string_value(post.get("id"))
            title = text_value(post.get("position"))
            if upstream_id is None or title is None:
                raise UpstreamError("Remote OK posting is missing an id or position")
            organization = text_value(post.get("company"))
            url = text_value(post.get("url")) or text_value(post.get("apply_url"))
            location = text_value(post.get("location"))
            tags = [text_value(tag) or "" for tag in _list_of(post.get("tags"))]
            salary_min = optional_int(post.get("salary_min"))
            salary_max = optional_int(post.get("salary_max"))
            records.append(
                {
                    "id": f"{self.provider_id}:{upstream_id}",
                    "upstream_id": upstream_id,
                    "title": title,
                    "organization": organization,
                    "url": url,
                    "location": location,
                    "published_at": _iso(post.get("date")),
                    "labels": _json_strings(tags),
                    "salary_min": salary_min,
                    "salary_max": salary_max,
                    "summary": _summary(post.get("description")),
                }
            )
            primitives.append(
                _job_posting(
                    self.provider_id,
                    upstream_id=upstream_id,
                    title=title,
                    organization=organization,
                    url=url,
                    location=location,
                    employment_type=None,
                    posted_at=post.get("date"),
                    valid_through=None,
                    description=post.get("description"),
                    attributes={"tags": _json_strings(tags), "epoch": post.get("epoch")},
                )
            )
        return AdapterResult(
            data={
                "tag": search.tag,
                "filter": "upstream-tag" if filtered else "local-limit",
                "feed_size": len(postings),
                "count": len(records),
                "records": records,
                "legal_notice": legal_notice,
                "summary_chars_max": SUMMARY_CHARS_MAX,
                "limitations": (
                    "Remote OK exposes a recent-postings feed; a tag narrows it upstream, "
                    "otherwise only the newest postings are read."
                ),
            },
            source_urls=[result.url],
            page=Page(next_cursor=None, total=len(postings)),
            primitives=primitives,
            attribution="Remote OK",
        )


class ContractsFinderAdapter(SourceAdapter):
    provider_id = "contracts-finder"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="UK Contracts Finder",
            description=(
                "Keyword search of UK public-sector contract notices, pipelines, and "
                "pre-procurement notices. The search endpoint returns at most 20 records per "
                "request and exposes no working page cursor, so results are the top hits only."
            ),
            homepage="https://www.contractsfinder.service.gov.uk",
            license="UK public sector information; notice text under Open Government Licence",
            attribution="Contracts Finder (UK Cabinet Office)",
            capabilities=(
                CapabilityDescriptor(
                    id="notices.search",
                    summary="Search UK contract opportunities by keyword, notice type, and status.",
                    input_model=ContractsFinderSearchOptions,
                ),
                BUYER_CONTACTS_CAPABILITY,
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"notices.search", BUYER_CONTACTS_CAPABILITY_ID}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == BUYER_CONTACTS_CAPABILITY_ID:
            return await lookup_buyer_contacts(self._http, cast(BuyerContactsOptions, options))
        if capability_id != "notices.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(ContractsFinderSearchOptions, options)
        criteria: dict[str, JsonValue] = {"types": [search.notice_type]}
        if search.keyword:
            criteria["keyword"] = search.keyword
        if search.status:
            criteria["statuses"] = [search.status]
        result = await self._http.post_json(
            "https://www.contractsfinder.service.gov.uk/api/rest/2/search_notices/json",
            allowed_hosts=CONTRACTS_FINDER_HOSTS,
            json_body={"searchCriteria": criteria, "size": search.size},
            headers={"Accept": "application/json"},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Contracts Finder response")
        notices = as_list(payload.get("noticeList"), context="Contracts Finder noticeList")
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for entry in notices:
            wrapper = as_object(entry, context="Contracts Finder result")
            item = as_object(wrapper.get("item"), context="Contracts Finder notice")
            identifier = text_value(item.get("noticeIdentifier")) or string_value(item.get("id"))
            title = text_value(item.get("title"))
            if identifier is None or title is None:
                raise UpstreamError("Contracts Finder notice is missing an identifier or title")
            title = unescape(title)
            url = f"https://www.contractsfinder.service.gov.uk/Notice/{quote(identifier)}"
            organization = text_value(item.get("organisationName"))
            published = text_value(item.get("publishedDate"))
            deadline = text_value(item.get("deadlineDate"))
            buyer_notice_id = published_notice_id(text_value(item.get("id")))
            notice_status = text_value(item.get("noticeStatus"))
            notice_type = text_value(item.get("noticeType"))
            region = text_value(item.get("regionText")) or text_value(item.get("region"))
            summary = _summary(item.get("description"))
            record: dict[str, JsonValue] = {
                "id": f"{self.provider_id}:{identifier}",
                "upstream_id": identifier,
                "title": title,
                "organization": organization,
                "url": url,
                "location": region,
                "published_at": _iso(published),
                "deadline": _iso(deadline),
                "status": notice_status,
                "buyer_notice_id": buyer_notice_id,
                "notice_type": notice_type,
                "cpv_codes": item.get("cpvCodes"),
                "value_high": item.get("valueHigh"),
                "summary": summary,
            }
            records.append(record)
            primitives.append(
                _notice_document(
                    self.provider_id,
                    upstream_id=identifier,
                    title=title,
                    url=url,
                    document_type=notice_type,
                    published_at=parse_datetime(published),
                    summary=summary,
                    attributes={
                        "status": notice_status,
                        "buyer_notice_id": buyer_notice_id,
                        "deadline": deadline,
                        "region": region,
                        "cpv_codes": item.get("cpvCodes"),
                        "value_high": item.get("valueHigh"),
                        "buyer": organization,
                    },
                )
            )
        total = optional_int(payload.get("hitCount"))
        return AdapterResult(
            data={
                "search_criteria": criteria,
                "total": total,
                "count": len(records),
                "records": records,
                "summary_chars_max": SUMMARY_CHARS_MAX,
                "page_limit": CONTRACTS_FINDER_PAGE_LIMIT,
                "limitations": (
                    "Contracts Finder caps a response at 20 records and the search endpoint "
                    "ignores page/cursor parameters, so this returns the top hits for the query."
                ),
            },
            source_urls=[result.url],
            page=Page(next_cursor=None, total=total),
            primitives=primitives,
            attribution="Contracts Finder (UK Cabinet Office)",
        )


class TedAdapter(SourceAdapter):
    provider_id = "ted"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Tenders Electronic Daily (TED)",
            description=(
                "Search EU public procurement notices published in TED by full-text keywords, "
                "optionally bounded by publication date and a CPV classification prefix."
            ),
            homepage="https://ted.europa.eu",
            license="TED notice data reuse permitted with attribution (EU Decision 2011/833/EU)",
            attribution="Tenders Electronic Daily, Publications Office of the European Union",
            capabilities=(
                CapabilityDescriptor(
                    id="notices.search",
                    summary="Full-text search of EU procurement notices, with date and CPV bounds.",
                    input_model=TedSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"notices.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "notices.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(TedSearchOptions, options)
        keywords = search.keywords.replace('"', " ").strip()
        if not keywords:
            raise UpstreamError("TED keywords must contain at least one word")
        clauses = [f'FT~"{keywords}"']
        if search.published_after:
            clauses.append(f"publication-date>={search.published_after.replace('-', '')}")
        if search.cpv:
            clauses.append(f"classification-cpv IN ({search.cpv}*)")
        query = " AND ".join(clauses)
        result = await self._http.post_json(
            "https://api.ted.europa.eu/v3/notices/search",
            allowed_hosts=TED_HOSTS,
            json_body={
                "query": query,
                "fields": _json_strings(TED_FIELDS),
                "page": search.page,
                "limit": search.limit,
            },
            headers={"Accept": "application/json"},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="TED response")
        notices = as_list(payload.get("notices"), context="TED notices")
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for entry in notices:
            notice = as_object(entry, context="TED notice")
            publication_number = string_value(notice.get("publication-number"))
            if publication_number is None:
                raise UpstreamError("TED notice is missing a publication number")
            title = (
                _first_language(notice.get("title-lot"))
                or _first_language(notice.get("title-proc"))
                or _first_language(notice.get("notice-title"))
                or publication_number
            )
            buyer = _first_language(notice.get("buyer-name"))
            url = _first_link(notice.get("links"))
            if url is None:
                url = f"https://ted.europa.eu/en/notice/{quote(publication_number)}/xml"
            published_value = notice.get("publication-date")
            published_at = _plain_date(published_value)
            notice_type = text_value(notice.get("notice-type"))
            deadline = _plain_date(notice.get("deadline-date-lot")) or _plain_date(
                notice.get("deadline-receipt-tender-date-lot")
            )
            country = _text_list(notice.get("buyer-country"))
            cpv_codes = list(dict.fromkeys(_text_list(notice.get("classification-cpv"))))
            summary: str | None = None
            records.append(
                {
                    "id": f"{self.provider_id}:{publication_number}",
                    "upstream_id": publication_number,
                    "title": title,
                    "organization": buyer,
                    "url": url,
                    "location": country[0] if country else None,
                    "published_at": published_at.isoformat() if published_at else None,
                    "deadline": deadline.isoformat() if deadline else None,
                    "notice_type": notice_type,
                    "cpv_codes": _json_strings(cpv_codes),
                    "estimated_value_lot": notice.get("estimated-value-lot"),
                    "summary": summary,
                }
            )
            primitives.append(
                _notice_document(
                    self.provider_id,
                    upstream_id=publication_number,
                    title=title,
                    url=url,
                    document_type=notice_type,
                    published_at=published_at,
                    summary=summary,
                    attributes={
                        "buyer": buyer,
                        "buyer_country": _json_strings(country),
                        "deadline": deadline.isoformat() if deadline else None,
                        "cpv_codes": _json_strings(cpv_codes),
                        "publication_number": publication_number,
                        "estimated_value_lot": notice.get("estimated-value-lot"),
                    },
                )
            )
        total = optional_int(payload.get("totalNoticeCount"))
        next_page = (
            search.page + 1 if total is not None and search.page * search.limit < total else None
        )
        return AdapterResult(
            data={
                "query": query,
                "total": total,
                "count": len(records),
                "records": records,
                "next_page": next_page,
                "limitations": (
                    "TED matches on its expert full-text syntax; each request returns one page "
                    "of search hits, not the notice body."
                ),
            },
            source_urls=[result.url],
            page=Page(next_cursor=str(next_page) if next_page else None, total=total),
            primitives=primitives,
            attribution="Tenders Electronic Daily, Publications Office of the European Union",
        )


class WorldBankProcurementAdapter(SourceAdapter):
    provider_id = "worldbank-procurement"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="World Bank procurement notices",
            description=(
                "Keyword search of World Bank project procurement notices for goods, works, "
                "and consulting opportunities in borrowing countries."
            ),
            homepage="https://projects.worldbank.org/en/projects-operations/procurement",
            license="World Bank open data; attribution to the World Bank required",
            attribution="World Bank Group",
            capabilities=(
                CapabilityDescriptor(
                    id="notices.search",
                    summary="Search World Bank procurement notices by keyword.",
                    input_model=WorldBankProcurementOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"notices.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "notices.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(WorldBankProcurementOptions, options)
        result = await self._http.get(
            "https://search.worldbank.org/api/v2/procnotices",
            allowed_hosts=WORLDBANK_HOSTS,
            params={
                "format": "json",
                "qterm": search.query,
                "rows": search.rows,
                "os": search.offset,
            },
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"World Bank procurement query not found: {search.query}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="World Bank response")
        notices = as_list(payload.get("procnotices"), context="World Bank procnotices")
        records: list[JsonValue] = []
        primitives: list[Primitive] = []
        for entry in notices:
            notice = as_object(entry, context="World Bank notice")
            notice_id = string_value(notice.get("id"))
            if notice_id is None:
                raise UpstreamError("World Bank notice is missing an id")
            title = text_value(notice.get("bid_description")) or text_value(
                notice.get("project_name")
            )
            if title is None:
                raise UpstreamError("World Bank notice is missing a title")
            url = (
                "https://projects.worldbank.org/en/projects-operations/"
                f"procurement-detail/{quote(notice_id)}"
            )
            summary = _summary(notice.get("notice_text"))
            published = _wb_date(text_value(notice.get("noticedate")))
            notice_type = text_value(notice.get("notice_type"))
            country = text_value(notice.get("project_ctry_name"))
            records.append(
                {
                    "id": f"{self.provider_id}:{notice_id}",
                    "upstream_id": notice_id,
                    "title": title,
                    "organization": text_value(notice.get("project_name")),
                    "url": url,
                    "location": country,
                    "published_at": _iso(published),
                    "deadline": _iso(notice.get("submission_date")),
                    "status": text_value(notice.get("notice_status")),
                    "notice_type": notice_type,
                    "reference": text_value(notice.get("bid_reference_no")),
                    "summary": summary,
                }
            )
            primitives.append(
                _notice_document(
                    self.provider_id,
                    upstream_id=notice_id,
                    title=title,
                    url=url,
                    document_type=notice_type,
                    published_at=parse_datetime(published),
                    summary=summary,
                    attributes={
                        "country": country,
                        "project": notice.get("project_name"),
                        "project_id": notice.get("project_id"),
                        "status": notice.get("notice_status"),
                        "reference": notice.get("bid_reference_no"),
                        "deadline": notice.get("submission_date"),
                    },
                )
            )
        total = _int_from(payload.get("total"))
        next_offset = search.offset + len(records)
        next_cursor = str(next_offset) if total is not None and next_offset < total else None
        return AdapterResult(
            data={
                "query": search.query,
                "total": total,
                "offset": search.offset,
                "count": len(records),
                "records": records,
                "next_offset": int(next_cursor) if next_cursor else None,
                "summary_chars_max": SUMMARY_CHARS_MAX,
                "limitations": (
                    "World Bank notices carry no buyer organisation; project name and country "
                    "identify the opportunity."
                ),
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            primitives=primitives,
            attribution="World Bank Group",
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        JobicyAdapter(http),
        RemoteOKAdapter(http),
        ContractsFinderAdapter(http),
        TedAdapter(http),
        WorldBankProcurementAdapter(http),
    ]
