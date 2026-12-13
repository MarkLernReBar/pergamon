from __future__ import annotations

from typing import cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.crossref_details import (
    ABSENCE_CAVEAT,
    DOI_PATTERN,
    merge_notices,
    normalize_doi,
    notices_from_filter_items,
    parse_references,
    parse_update_entries,
    work_title,
)
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int

CROSSREF_HOSTS = ("api.crossref.org",)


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
                "ran": filter_note is None,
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
