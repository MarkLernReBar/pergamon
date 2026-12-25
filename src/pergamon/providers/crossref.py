from __future__ import annotations

import calendar
import re
from datetime import date
from typing import cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.crossref_details import (
    ABSENCE_CAVEAT,
    DOI_PATTERN,
    merge_notices,
    normalize_doi,
    notices_from_filter_items,
    parse_references,
    parse_update_entries,
    work_date,
    work_title,
)
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int

CROSSREF_HOSTS = ("api.crossref.org",)

_PARTIAL_DATE = re.compile(r"^(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?$")
_ARTICLE_SELECT = (
    "DOI,title,container-title,ISSN,publisher,type,URL,author,issued,published,"
    "is-referenced-by-count"
)
ARTICLES_CAVEAT = (
    "Crossref records publication type. Verify whether a work was peer reviewed. "
    "cited_by_count counts incoming citations matched by Crossref. Coverage varies by publisher. "
    "An absent count means it was unavailable. Zero means Crossref reported none."
)


def _date_bounds(value: str) -> tuple[date, date]:
    """First and last calendar day covered by a YYYY, YYYY-MM or YYYY-MM-DD string."""
    match = _PARTIAL_DATE.match(value)
    if match is None:
        raise ValueError("Use YYYY, YYYY-MM or YYYY-MM-DD.")
    year = int(match.group(1))
    month = int(match.group(2)) if match.group(2) else None
    day = int(match.group(3)) if match.group(3) else None
    try:
        if month is None:
            return date(year, 1, 1), date(year, 12, 31)
        last = calendar.monthrange(year, month)[1]
        if day is None:
            return date(year, month, 1), date(year, month, last)
        return date(year, month, day), date(year, month, day)
    except (ValueError, calendar.IllegalMonthError) as exc:
        raise ValueError(f"{value} is not a real calendar date.") from exc


class ArticlesSearchOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    topic: str = Field(min_length=1, max_length=500)
    from_date: str | None = Field(default=None, max_length=10)
    until_date: str | None = Field(default=None, max_length=10)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)

    @field_validator("from_date", "until_date")
    @classmethod
    def _check_date(cls, value: str | None) -> str | None:
        if value is not None:
            _date_bounds(value)
        return value

    @model_validator(mode="after")
    def _check_order(self) -> ArticlesSearchOptions:
        if self.from_date and self.until_date:
            if _date_bounds(self.from_date)[0] > _date_bounds(self.until_date)[1]:
                raise ValueError("from_date must not be after until_date.")
        return self


class WorksSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)
    filter: str | None = Field(default=None, max_length=1_000)
    sort: str | None = Field(default=None, max_length=80)
    order: str | None = Field(default=None, pattern=r"^(asc|desc)$")


class WorkOptions(BaseModel):
    doi: str = Field(min_length=3, max_length=300)


class JournalOptions(BaseModel):
    issn: str = Field(pattern=r"^\d{4}-?\d{3}[\dXx]$")


class WorkUpdatesOptions(BaseModel):
    doi: str = Field(pattern=DOI_PATTERN, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class WorkReferencesOptions(BaseModel):
    doi: str = Field(pattern=DOI_PATTERN, max_length=300)
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=100_000)


class JournalWorksOptions(BaseModel):
    issn: str = Field(pattern=r"^\d{4}-?\d{3}[\dXx]$")
    query: str | None = Field(default=None, min_length=1, max_length=500)
    filter: str | None = Field(default=None, max_length=1_000)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class CrossrefAdapter(SourceAdapter):
    provider_id = "crossref"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Crossref",
            description=(
                "Search scholarly works, retrieve DOI metadata, check corrections and "
                "retractions, read cited references, and list a journal's works."
            ),
            homepage="https://www.crossref.org",
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
            capabilities=(
                CapabilityDescriptor(
                    id="works.search",
                    summary="Search Crossref works by free text with offset pagination.",
                    input_model=WorksSearchOptions,
                ),
                CapabilityDescriptor(
                    id="articles.search",
                    summary=(
                        "Search Crossref journal articles by topic with optional inclusive "
                        "publication dates (YYYY, YYYY-MM or YYYY-MM-DD); returns DOI, title, "
                        "journal, date precision and Crossref's incoming citation count. "
                        "Journal-article type is not proof of peer review."
                    ),
                    input_model=ArticlesSearchOptions,
                ),
                CapabilityDescriptor(
                    id="works.get",
                    summary="Retrieve citation metadata for one Crossref work by DOI.",
                    input_model=WorkOptions,
                ),
                CapabilityDescriptor(
                    id="journals.get",
                    summary="Retrieve journal metadata and DOI counts by ISSN.",
                    input_model=JournalOptions,
                ),
                CapabilityDescriptor(
                    id="works.updates",
                    summary=(
                        "List Crossref corrections, retractions and other updates recorded "
                        "for a DOI, in both directions. Absence is not proof of no update."
                    ),
                    input_model=WorkUpdatesOptions,
                ),
                CapabilityDescriptor(
                    id="works.references",
                    summary="List the references a publisher deposited for a DOI, with paging.",
                    input_model=WorkReferencesOptions,
                ),
                CapabilityDescriptor(
                    id="journals.works",
                    summary="List works in a journal by ISSN, with optional filter and paging.",
                    input_model=JournalWorksOptions,
                ),
            ),
        )

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "works.search":
            return await self._search_works(cast(WorksSearchOptions, options))
        if capability_id == "articles.search":
            return await self._search_articles(cast(ArticlesSearchOptions, options))
        if capability_id == "works.get":
            return await self._get_work(cast(WorkOptions, options))
        if capability_id == "journals.get":
            return await self._get_journal(cast(JournalOptions, options))
        if capability_id == "works.updates":
            return await self._work_updates(cast(WorkUpdatesOptions, options))
        if capability_id == "works.references":
            return await self._work_references(cast(WorkReferencesOptions, options))
        if capability_id == "journals.works":
            return await self._journal_works(cast(JournalWorksOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search_works(self, options: WorksSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "query": options.query,
            "rows": options.limit,
            "offset": options.offset,
        }
        if options.filter:
            params["filter"] = options.filter
        if options.sort:
            params["sort"] = options.sort
        if options.order:
            params["order"] = options.order
        result = await self._http.get(
            "https://api.crossref.org/works",
            allowed_hosts=CROSSREF_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref works response")
        message = as_object(payload.get("message"), context="Crossref message")
        items = as_list(message.get("items"), context="Crossref items")
        total = optional_int(message.get("total-results"))
        next_cursor = None
        if total is not None and options.offset + len(items) < total:
            next_cursor = str(options.offset + options.limit)
        data: dict[str, JsonValue] = {
            "query": options.query,
            "items": items,
            "count": len(items),
            "total": total,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )

    async def _search_articles(self, options: ArticlesSearchOptions) -> AdapterResult:
        filters = ["type:journal-article"]
        if options.from_date:
            filters.append(f"from-pub-date:{options.from_date}")
        if options.until_date:
            filters.append(f"until-pub-date:{options.until_date}")
        result = await self._http.get(
            "https://api.crossref.org/works",
            allowed_hosts=CROSSREF_HOSTS,
            params={
                "query": options.topic,
                "filter": ",".join(filters),
                "select": _ARTICLE_SELECT,
                "rows": options.limit,
                "offset": options.offset,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref articles response")
        message = as_object(payload.get("message"), context="Crossref message")
        items = as_list(message.get("items"), context="Crossref items")
        total = optional_int(message.get("total-results"))
        next_cursor = None
        if items and total is not None and options.offset + len(items) < total:
            next_cursor = str(options.offset + len(items))
        data: dict[str, JsonValue] = {
            "topic": options.topic,
            "from_date": options.from_date,
            "until_date": options.until_date,
            "articles": [_article_row(item) for item in items],
            "items": items,
            "count": len(items),
            "total": total,
            "caveat": ARTICLES_CAVEAT,
            "limitations": ARTICLES_CAVEAT,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.source_url()],
            upstream_status=result.status_code,
            page=Page(next_cursor=next_cursor, total=total),
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )

    async def _get_work(self, options: WorkOptions) -> AdapterResult:
        message, url = await self._fetch_work(normalize_doi(options.doi))
        return AdapterResult(
            data={"work": message},
            source_urls=[url],
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )

    async def _get_journal(self, options: JournalOptions) -> AdapterResult:
        issn = options.issn.replace("-", "")
        result = await self._http.get(
            f"https://api.crossref.org/journals/{issn}",
            allowed_hosts=CROSSREF_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Crossref journal not found: {options.issn}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref journal response")
        message = as_object(payload.get("message"), context="Crossref journal")
        return AdapterResult(
            data={"journal": message},
            source_urls=[result.url],
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )

    async def _fetch_work(self, doi: str) -> tuple[dict[str, JsonValue], str]:
        result = await self._http.get(
            f"https://api.crossref.org/works/{quote(doi, safe='')}",
            allowed_hosts=CROSSREF_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Crossref work not found: {doi}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref work response")
        return as_object(payload.get("message"), context="Crossref work"), result.url

    async def _work_updates(self, options: WorkUpdatesOptions) -> AdapterResult:
        doi = normalize_doi(options.doi)
        work, work_url = await self._fetch_work(doi)
        source_urls = [work_url]
        updated_by = parse_update_entries(work.get("updated-by"), "updated-by", found_in="work")
        update_to = parse_update_entries(work.get("update-to"), "update-to", found_in="work")

        filter_note: str | None = None
        filter_total: int | None = None
        filter_notices = []
        next_cursor = None
        if "," in doi:
            # A comma separates filters in Crossref's syntax and has no documented escape.
            filter_note = (
                "The notice search was not run because this DOI contains a comma, which "
                "Crossref's filter syntax cannot carry. Only the work's own fields were read."
            )
        else:
            found = await self._http.get(
                "https://api.crossref.org/works",
                allowed_hosts=CROSSREF_HOSTS,
                params={
                    "filter": f"updates:{doi}",
                    "rows": options.limit,
                    "offset": options.offset,
                    "select": "DOI,title,update-to",
                },
            )
            ensure_success(found, provider=self.provider_id)
            source_urls.append(found.url)
            message = as_object(
                as_object(found.json(), context="Crossref updates response").get("message"),
                context="Crossref updates message",
            )
            items = as_list(message.get("items"), context="Crossref update items")
            filter_total = optional_int(message.get("total-results"))
            filter_notices = notices_from_filter_items(items, doi)
            if not filter_notices and (items or (filter_total or 0) > options.offset):
                # Every work this search lists names the DOI, so an unread one may be a retraction.
                unread = "Crossref found notices for this DOI, but they could not be read"
                if not updated_by:
                    raise UpstreamError(unread)
                filter_note = f"{unread}. Only the work's own fields were read."
            if filter_total is not None and options.offset + len(items) < filter_total:
                next_cursor = str(options.offset + options.limit)

        notices = merge_notices(updated_by, filter_notices)
        recorded = bool(notices or update_to)
        data: dict[str, JsonValue] = {
            "doi": doi,
            "title": work_title(work),
            "status": "updates_recorded" if recorded else "none_recorded",
            "updated_by": [n.model_dump(mode="json") for n in notices],
            "update_to": [n.model_dump(mode="json") for n in update_to],
            "notice_search": {
                "ran": "," not in doi,
                "total": filter_total,
                "offset": options.offset,
                "note": filter_note,
            },
            "update_policy": work.get("update-policy"),
            "caveat": ABSENCE_CAVEAT,
            "limitations": f"{ABSENCE_CAVEAT} {filter_note}" if filter_note else ABSENCE_CAVEAT,
        }
        return AdapterResult(
            data=data,
            source_urls=source_urls,
            page=Page(next_cursor=next_cursor, total=filter_total),
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref; retraction data from Retraction Watch where source says so",
        )

    async def _work_references(self, options: WorkReferencesOptions) -> AdapterResult:
        doi = normalize_doi(options.doi)
        work, work_url = await self._fetch_work(doi)
        references = parse_references(work)
        declared = optional_int(work.get("references-count"))
        if declared is None:
            declared = optional_int(work.get("reference-count"))
        page_items = (
            references[options.offset : options.offset + options.limit] if references else []
        )
        deposited = len(references) if references is not None else None
        next_cursor = None
        if deposited is not None and options.offset + len(page_items) < deposited:
            next_cursor = str(options.offset + options.limit)
        note = None
        if references is None:
            note = (
                "Crossref returned no reference list for this DOI. The publisher may not "
                "deposit references or may keep them closed, so this is not evidence the work "
                "cites nothing."
            )
        elif declared is not None and declared != deposited:
            note = f"Crossref reports {declared} references but returned {deposited}."
        data: dict[str, JsonValue] = {
            "doi": doi,
            "title": work_title(work),
            "reference_count": declared,
            "deposited": deposited,
            "offset": options.offset,
            "count": len(page_items),
            "items": [r.model_dump(mode="json", exclude_none=True) for r in page_items],
            "note": note,
            "limitations": note,
        }
        return AdapterResult(
            data=data,
            source_urls=[work_url],
            page=Page(next_cursor=next_cursor, total=deposited),
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )

    async def _journal_works(self, options: JournalWorksOptions) -> AdapterResult:
        issn = options.issn.replace("-", "")
        params: dict[str, str | int | float | bool | None] = {
            "rows": options.limit,
            "offset": options.offset,
        }
        if options.query:
            params["query"] = options.query
        if options.filter:
            params["filter"] = options.filter
        result = await self._http.get(
            f"https://api.crossref.org/journals/{issn}/works",
            allowed_hosts=CROSSREF_HOSTS,
            params=params,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Crossref journal not found: {options.issn}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Crossref journal works response")
        message = as_object(payload.get("message"), context="Crossref journal works message")
        items = as_list(message.get("items"), context="Crossref journal works items")
        total = optional_int(message.get("total-results"))
        next_cursor = None
        if total is not None and options.offset + len(items) < total:
            next_cursor = str(options.offset + options.limit)
        data: dict[str, JsonValue] = {
            "issn": options.issn,
            "items": items,
            "count": len(items),
            "total": total,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            license="CC0 metadata; individual content licenses vary",
            attribution="Crossref",
        )


def _first_text(value: JsonValue | None) -> str | None:
    values = value if isinstance(value, list) else [value]
    for item in values:
        if isinstance(item, str) and item.strip():
            return item.strip()
    return None


def _article_row(item: JsonValue) -> dict[str, JsonValue]:
    record = as_object(item, context="Crossref article")
    _, text, source = work_date(record)
    precision = {4: "year", 7: "month", 10: "day"}.get(len(text)) if text else None
    count = record.get("is-referenced-by-count")
    cited_by = count if type(count) is int else None
    return {
        "doi": _first_text(record.get("DOI")),
        "title": _first_text(record.get("title")),
        "journal": _first_text(record.get("container-title")),
        "publisher": _first_text(record.get("publisher")),
        "type": _first_text(record.get("type")),
        "url": _first_text(record.get("URL")),
        "date": text,
        "year": int(text[:4]) if text else None,
        "date_precision": precision,
        "date_source": source,
        "cited_by_count": cited_by,
    }
