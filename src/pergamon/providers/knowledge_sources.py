"""Keyless scholarly and specialist knowledge sources.

Five public, keyless upstreams with one shared option vocabulary:
``query`` + ``limit`` + ``page`` for search, ``id`` for exact record retrieval.
Each search returns compact records, a primary identifier, a record link and
the provenance URL of the upstream request.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import parse_datetime
from pergamon.primitives import Organization, Primitive, Publication
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import (
    as_list,
    as_object,
    named_rows,
    optional_int,
    optional_object,
)

OPENALEX_HOSTS = ("api.openalex.org",)
NTRS_HOSTS = ("ntrs.nasa.gov",)
DOAJ_HOSTS = ("doaj.org",)
HAL_HOSTS = ("api.archives-ouvertes.fr",)
OPENREVIEW_HOSTS = ("api2.openreview.net",)

HAL_FIELDS = (
    "docid,title_s,authFullName_s,doiId_s,uri_s,producedDateY_i,docType_s,"
    "language_s,journalTitle_s,abstract_s"
)


def _text(value: JsonValue | None) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _identifier(value: JsonValue | None) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value)
    return _text(value)


def _texts(value: JsonValue | None) -> list[str]:
    if not isinstance(value, list):
        return []
    return [text for item in value if (text := _text(item))]


def _datetime(value: JsonValue | None) -> datetime | None:
    if isinstance(value, str):
        value = re.sub(r"(\.\d{6})\d+", r"\1", value.strip())
    return parse_datetime(value)


def _epoch_ms(value: JsonValue | None) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)


def _items(value: JsonValue | None) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _first(value: JsonValue | None) -> JsonValue | None:
    items = _items(value)
    return items[0] if items else value


def _publication(
    provider: str,
    source_id: str,
    title: str,
    *,
    url: str | None = None,
    summary: str | None = None,
    authors: list[str] | None = None,
    venue: str | None = None,
    doi: str | None = None,
    published_at: datetime | None = None,
    identifiers: dict[str, str] | None = None,
    labels: list[str] | None = None,
    attributes: dict[str, JsonValue] | None = None,
) -> Publication:
    merged = {"source_id": source_id, **(identifiers or {})}
    return Publication(
        id=f"{provider}:{source_id}",
        provider=provider,
        title=title,
        summary=summary,
        url=url,
        authors=authors or [],
        venue=venue,
        doi=doi,
        published_at=published_at,
        identifiers=merged,
        labels=labels or [],
        attributes=attributes or {},
    )


def _search_result(
    *,
    query: str,
    records: list[dict[str, JsonValue]],
    primitives: Sequence[Primitive],
    total: int | None,
    page: int,
    limit: int,
    source_url: str,
    license_text: str,
    attribution: str,
) -> AdapterResult:
    kept, note = named_rows(records, len(records), "id", "title", context=attribution)
    next_cursor = None
    if total is not None and page * limit < total:
        next_cursor = str(page + 1)
    return AdapterResult(
        data={"query": query, "items": kept, "count": len(kept), "total": total, **note},
        source_urls=[source_url],
        page=Page(next_cursor=next_cursor, total=total),
        primitives=[item for item, row in zip(primitives, records, strict=True) if row in kept],
        license=license_text,
        attribution=attribution,
    )


def _readable(record: dict[str, JsonValue], source: str) -> dict[str, JsonValue]:
    if not record.get("id") and not record.get("title"):
        raise UpstreamError(f"The {source} record could not be read")
    return record


class _Options(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OpenAlexWorksSearchOptions(_Options):
    query: str = Field(min_length=1, max_length=400)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=100)
    filter: str | None = Field(default=None, max_length=400)


class OpenAlexWorkOptions(_Options):
    id: str = Field(
        min_length=3,
        max_length=300,
        pattern=(
            r"^(?:https?://openalex\.org/)?W\d{1,15}$"
            r"|^(?:https?://(?:dx\.)?doi\.org/|doi:)?10\.\d{4,9}/\S+$"
        ),
        description="OpenAlex work id (W123) or DOI (10.x/y).",
    )


def _openalex_doi(value: JsonValue | None) -> str | None:
    text = _text(value)
    if text is None:
        return None
    return text.removeprefix("https://doi.org/").removeprefix("http://doi.org/") or None


def _openalex_record(work: dict[str, JsonValue]) -> dict[str, JsonValue]:
    work_id = _text(work.get("id")) or ""
    source_id = work_id.rsplit("/", 1)[-1] or work_id
    location = optional_object(work.get("primary_location")) or {}
    venue_source = optional_object(location.get("source")) or {}
    authors: list[str] = []
    for entry in _items(work.get("authorships")):
        authorship = as_object(entry)
        author = optional_object(authorship.get("author")) or {}
        name = _text(author.get("display_name")) or _text(authorship.get("raw_author_name"))
        if name:
            authors.append(name)
    open_access = optional_object(work.get("open_access")) or {}
    doi = _openalex_doi(work.get("doi"))
    return {
        "id": source_id,
        "doi": doi,
        "title": _text(work.get("display_name")) or _text(work.get("title")),
        "year": optional_int(work.get("publication_year")),
        "type": _text(work.get("type")),
        "venue": _text(venue_source.get("display_name")),
        "url": _text(location.get("landing_page_url"))
        or (f"https://doi.org/{doi}" if doi else work_id),
        "authors": cast(JsonValue, authors),
        "cited_by_count": optional_int(work.get("cited_by_count")),
        "open_access": _text(open_access.get("oa_status")),
        "published": _text(work.get("publication_date")),
    }


def _openalex_primitive(record: dict[str, JsonValue]) -> Publication:
    source_id = _text(record.get("id")) or "unknown"
    doi = _text(record.get("doi"))
    labels = [text for key in ("type", "open_access") if (text := _text(record.get(key)))]
    return _publication(
        "openalex",
        source_id,
        _text(record.get("title")) or source_id,
        url=_text(record.get("url")),
        authors=_texts(record.get("authors")),
        venue=_text(record.get("venue")),
        doi=doi,
        published_at=_datetime(record.get("published")),
        identifiers={"openalex": source_id, **({"doi": doi} if doi else {})},
        labels=labels,
        attributes={
            "cited_by_count": record.get("cited_by_count"),
            "type": record.get("type"),
        },
    )


class OpenAlexAdapter(SourceAdapter):
    provider_id = "openalex"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OpenAlex",
            description="Search scholarly works and fetch one work by DOI or OpenAlex id.",
            homepage="https://openalex.org",
            license="CC0 1.0 metadata; linked full text keeps its own licence",
            attribution="OpenAlex (OurResearch)",
            capabilities=(
                CapabilityDescriptor(
                    id="works.search",
                    summary="Search works by keyword with page-based paging.",
                    input_model=OpenAlexWorksSearchOptions,
                ),
                CapabilityDescriptor(
                    id="works.get",
                    summary="Fetch one work by DOI or OpenAlex work id.",
                    input_model=OpenAlexWorkOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"works.search", "works.get"}

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "works.search":
            return await self._search(options)
        if capability_id == "works.get":
            return await self._get(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, OpenAlexWorksSearchOptions)
        params: dict[str, str | int | float | bool | None] = {
            "search": options.query,
            "per-page": options.limit,
            "page": options.page,
        }
        if options.filter:
            params["filter"] = options.filter
        result = await self._http.get(
            "https://api.openalex.org/works",
            allowed_hosts=OPENALEX_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="OpenAlex response")
        meta = optional_object(payload.get("meta")) or {}
        records = [
            _openalex_record(as_object(item)) for item in as_list(payload.get("results")) or []
        ]
        return _search_result(
            query=options.query,
            records=records,
            primitives=[_openalex_primitive(record) for record in records],
            total=optional_int(meta.get("count")),
            page=options.page,
            limit=options.limit,
            source_url=result.url,
            license_text="CC0 1.0 metadata; linked full text keeps its own licence",
            attribution="OpenAlex (OurResearch)",
        )

    async def _get(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, OpenAlexWorkOptions)
        value = options.id.strip()
        for prefix in ("https://openalex.org/", "http://openalex.org/"):
            value = value.removeprefix(prefix)
        if re.fullmatch(r"W\d+", value):
            path = value
        else:
            for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
                value = value.removeprefix(prefix)
            path = f"doi:{quote(value, safe='/')}"
        result = await self._http.get(
            f"https://api.openalex.org/works/{path}",
            allowed_hosts=OPENALEX_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"OpenAlex work not found: {options.id}")
        ensure_success(result, provider=self.provider_id)
        work = as_object(result.json(), context="OpenAlex work")
        record = _readable(_openalex_record(work), "OpenAlex")
        return AdapterResult(
            data={"work": record},
            source_urls=[result.url],
            primitives=[_openalex_primitive(record)],
            license="CC0 1.0 metadata; linked full text keeps its own licence",
            attribution="OpenAlex (OurResearch)",
        )


class NTRSSearchOptions(_Options):
    query: str = Field(min_length=1, max_length=400)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=100)


class NTRSCitationOptions(_Options):
    id: str = Field(pattern=r"^\d{1,14}$", description="NTRS citation id, e.g. 20230014843.")


def _ntrs_record(record: dict[str, JsonValue]) -> dict[str, JsonValue]:
    source_id = _identifier(record.get("id")) or ""
    authors: list[str] = []
    for entry in _items(record.get("authorAffiliations")):
        affiliation = as_object(entry)
        meta = optional_object(affiliation.get("meta")) or {}
        author = optional_object(meta.get("author")) or {}
        name = _text(author.get("name"))
        if name:
            authors.append(name)
    return {
        "id": source_id,
        "title": _text(record.get("title")),
        "sti_type": _text(record.get("stiType")),
        "published": _text(record.get("distributionDate")),
        "url": f"https://ntrs.nasa.gov/citations/{source_id}",
        "authors": cast(JsonValue, authors),
        "keywords": cast(JsonValue, _texts(record.get("keywords"))),
        "abstract": _text(record.get("abstract")),
    }


def _ntrs_primitive(record: dict[str, JsonValue]) -> Publication:
    source_id = _text(record.get("id")) or "unknown"
    labels = [text for key in ("sti_type",) if (text := _text(record.get(key)))]
    return _publication(
        "nasa-ntrs",
        source_id,
        _text(record.get("title")) or source_id,
        url=_text(record.get("url")),
        summary=_text(record.get("abstract")),
        authors=_texts(record.get("authors")),
        published_at=_datetime(record.get("published")),
        identifiers={"ntrs_id": source_id},
        labels=labels,
        attributes={"keywords": record.get("keywords")},
    )


class NTRSAdapter(SourceAdapter):
    provider_id = "nasa-ntrs"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NASA NTRS",
            description="Search NASA's public technical report server and fetch one citation.",
            homepage="https://ntrs.nasa.gov",
            license="NASA public domain; some records include third-party material",
            attribution="NASA Scientific and Technical Information Program",
            capabilities=(
                CapabilityDescriptor(
                    id="citations.search",
                    summary="Keyword search over NTRS citations with page-based paging.",
                    input_model=NTRSSearchOptions,
                ),
                CapabilityDescriptor(
                    id="citations.get",
                    summary="Fetch one NTRS citation by numeric id.",
                    input_model=NTRSCitationOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"citations.search", "citations.get"}

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "citations.search":
            return await self._search(options)
        if capability_id == "citations.get":
            return await self._get(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, NTRSSearchOptions)
        result = await self._http.post_json(
            "https://ntrs.nasa.gov/api/citations/search",
            allowed_hosts=NTRS_HOSTS,
            json_body={
                "q": options.query,
                "page": {"size": options.limit, "from": (options.page - 1) * options.limit},
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="NTRS response")
        stats = optional_object(payload.get("stats")) or {}
        records = [_ntrs_record(as_object(item)) for item in as_list(payload.get("results")) or []]
        return _search_result(
            query=options.query,
            records=records,
            primitives=[_ntrs_primitive(record) for record in records],
            total=optional_int(stats.get("total")),
            page=options.page,
            limit=options.limit,
            source_url=result.url,
            license_text="NASA public domain; some records include third-party material",
            attribution="NASA Scientific and Technical Information Program",
        )

    async def _get(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, NTRSCitationOptions)
        result = await self._http.get(
            f"https://ntrs.nasa.gov/api/citations/{options.id}",
            allowed_hosts=NTRS_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"NTRS citation not found: {options.id}")
        ensure_success(result, provider=self.provider_id)
        citation = as_object(result.json(), context="NTRS citation")
        record = _readable(_ntrs_record(citation), "NTRS")
        return AdapterResult(
            data={"citation": record},
            source_urls=[result.url],
            primitives=[_ntrs_primitive(record)],
            license="NASA public domain; some records include third-party material",
            attribution="NASA Scientific and Technical Information Program",
        )


class DOAJArticlesSearchOptions(_Options):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=100)


class DOAJArticleOptions(_Options):
    id: str = Field(pattern=r"^[0-9a-f]{32}$", description="DOAJ article id (32 hex chars).")


def _doaj_doi(bibjson: dict[str, JsonValue]) -> str | None:
    for entry in _items(bibjson.get("identifier")):
        identifier = as_object(entry)
        if _text(identifier.get("type")) == "doi":
            return _text(identifier.get("id"))
    return None


def _doaj_record(item: dict[str, JsonValue]) -> dict[str, JsonValue]:
    source_id = _text(item.get("id")) or ""
    bibjson = optional_object(item.get("bibjson")) or {}
    journal = optional_object(bibjson.get("journal")) or {}
    authors: list[str] = []
    for entry in _items(bibjson.get("author")):
        author = as_object(entry)
        name = _text(author.get("name"))
        if name:
            authors.append(name)
    return {
        "id": source_id,
        "title": _text(bibjson.get("title")),
        "authors": cast(JsonValue, authors),
        "year": optional_int(bibjson.get("year")),
        "journal": _text(journal.get("title")),
        "doi": _doaj_doi(bibjson),
        "url": f"https://doaj.org/article/{source_id}",
        "abstract": _text(bibjson.get("abstract")),
        "links": _items(bibjson.get("link")),
    }


def _doaj_primitive(record: dict[str, JsonValue]) -> Publication:
    source_id = _text(record.get("id")) or "unknown"
    doi = _text(record.get("doi"))
    return _publication(
        "doaj",
        source_id,
        _text(record.get("title")) or source_id,
        url=_text(record.get("url")),
        summary=_text(record.get("abstract")),
        authors=_texts(record.get("authors")),
        venue=_text(record.get("journal")),
        doi=doi,
        published_at=_datetime(record.get("year")),
        identifiers={"doaj": source_id, **({"doi": doi} if doi else {})},
        attributes={"year": record.get("year")},
    )


class DOAJAdapter(SourceAdapter):
    provider_id = "doaj"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="DOAJ",
            description="Search open-access journal articles and fetch one DOAJ article record.",
            homepage="https://doaj.org",
            license="Article metadata CC0 1.0; DOAJ site content CC BY-SA 4.0",
            attribution="Directory of Open Access Journals",
            capabilities=(
                CapabilityDescriptor(
                    id="articles.search",
                    summary=(
                        "Search open-access journal articles by keyword in DOAJ, "
                        "one page at a time."
                    ),
                    input_model=DOAJArticlesSearchOptions,
                ),
                CapabilityDescriptor(
                    id="articles.get",
                    summary="Fetch one DOAJ article by its 32-character id.",
                    input_model=DOAJArticleOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"articles.search", "articles.get"}

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "articles.search":
            return await self._search(options)
        if capability_id == "articles.get":
            return await self._get(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, DOAJArticlesSearchOptions)
        result = await self._http.get(
            f"https://doaj.org/api/v4/search/articles/{quote(options.query, safe='')}",
            allowed_hosts=DOAJ_HOSTS,
            params={"pageSize": options.limit, "page": options.page},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="DOAJ response")
        records = [_doaj_record(as_object(item)) for item in as_list(payload.get("results")) or []]
        return _search_result(
            query=options.query,
            records=records,
            primitives=[_doaj_primitive(record) for record in records],
            total=optional_int(payload.get("total")),
            page=options.page,
            limit=options.limit,
            source_url=result.url,
            license_text="Article metadata CC0 1.0; DOAJ site content CC BY-SA 4.0",
            attribution="Directory of Open Access Journals",
        )

    async def _get(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, DOAJArticleOptions)
        result = await self._http.get(
            f"https://doaj.org/api/v4/articles/{options.id}",
            allowed_hosts=DOAJ_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"DOAJ article not found: {options.id}")
        ensure_success(result, provider=self.provider_id)
        article = as_object(result.json(), context="DOAJ article")
        record = _readable(_doaj_record(article), "DOAJ")
        return AdapterResult(
            data={"article": record},
            source_urls=[result.url],
            primitives=[_doaj_primitive(record)],
            license="Article metadata CC0 1.0; DOAJ site content CC BY-SA 4.0",
            attribution="Directory of Open Access Journals",
        )


class HALPublicationsSearchOptions(_Options):
    query: str = Field(min_length=1, max_length=400)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=100)
    sort: str | None = Field(
        default=None,
        max_length=80,
        pattern=r"^[A-Za-z][A-Za-z0-9_]* (asc|desc)$",
        description="HAL sort clause, e.g. 'producedDateY_i desc'.",
    )


class HALPublicationOptions(_Options):
    id: str = Field(pattern=r"^\d{1,12}$", description="HAL docid, e.g. 4642650.")


def _hal_record(document: dict[str, JsonValue]) -> dict[str, JsonValue]:
    source_id = _text(document.get("docid")) or ""
    year = optional_int(document.get("producedDateY_i"))
    return {
        "id": source_id,
        "title": _text(_first(document.get("title_s"))),
        "authors": cast(JsonValue, _texts(document.get("authFullName_s"))),
        "year": year,
        "doc_type": _text(document.get("docType_s")),
        "journal": _text(document.get("journalTitle_s")),
        "doi": _text(document.get("doiId_s")),
        "url": _text(document.get("uri_s")),
        "language": _text(_first(document.get("language_s"))),
        "abstract": _text(_first(document.get("abstract_s"))),
    }


def _hal_primitive(record: dict[str, JsonValue]) -> Publication:
    source_id = _text(record.get("id")) or "unknown"
    doi = _text(record.get("doi"))
    labels = [text for key in ("doc_type",) if (text := _text(record.get(key)))]
    return _publication(
        "hal",
        source_id,
        _text(record.get("title")) or source_id,
        url=_text(record.get("url")),
        summary=_text(record.get("abstract")),
        authors=_texts(record.get("authors")),
        venue=_text(record.get("journal")),
        doi=doi,
        published_at=_datetime(record.get("year")),
        identifiers={"hal": source_id, **({"doi": doi} if doi else {})},
        labels=labels,
        attributes={"language": record.get("language"), "year": record.get("year")},
    )


class HALAdapter(SourceAdapter):
    provider_id = "hal"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="HAL Open Archive",
            description="Search HAL deposits and fetch one record by HAL docid.",
            homepage="https://hal.science",
            license="HAL metadata CC0 1.0; deposit full text keeps its own licence",
            attribution="HAL (CCSD)",
            capabilities=(
                CapabilityDescriptor(
                    id="publications.search",
                    summary="Keyword search over HAL deposits with page-based paging.",
                    input_model=HALPublicationsSearchOptions,
                ),
                CapabilityDescriptor(
                    id="publications.get",
                    summary="Fetch one HAL record by docid.",
                    input_model=HALPublicationOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"publications.search", "publications.get"}

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "publications.search":
            return await self._search(options)
        if capability_id == "publications.get":
            return await self._get(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, HALPublicationsSearchOptions)
        params: dict[str, str | int | float | bool | None] = {
            "q": options.query,
            "rows": options.limit,
            "start": (options.page - 1) * options.limit,
            "fl": HAL_FIELDS,
            "wt": "json",
        }
        if options.sort:
            params["sort"] = options.sort
        result = await self._http.get(
            "https://api.archives-ouvertes.fr/search/",
            allowed_hosts=HAL_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="HAL response")
        response = as_object(payload.get("response"), context="HAL response body")
        records = [_hal_record(as_object(item)) for item in as_list(response.get("docs")) or []]
        return _search_result(
            query=options.query,
            records=records,
            primitives=[_hal_primitive(record) for record in records],
            total=optional_int(response.get("numFound")),
            page=options.page,
            limit=options.limit,
            source_url=result.url,
            license_text="HAL metadata CC0 1.0; deposit full text keeps its own licence",
            attribution="HAL (CCSD)",
        )

    async def _get(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, HALPublicationOptions)
        result = await self._http.get(
            "https://api.archives-ouvertes.fr/search/",
            allowed_hosts=HAL_HOSTS,
            params={"q": f"docid:{options.id}", "rows": 1, "fl": HAL_FIELDS, "wt": "json"},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="HAL response")
        response = as_object(payload.get("response"), context="HAL response body")
        documents = as_list(response.get("docs")) or []
        if not documents:
            raise ResourceNotFound(f"HAL record not found: {options.id}")
        record = _readable(_hal_record(as_object(documents[0])), "HAL")
        return AdapterResult(
            data={"publication": record},
            source_urls=[result.url],
            primitives=[_hal_primitive(record)],
            license="HAL metadata CC0 1.0; deposit full text keeps its own licence",
            attribution="HAL (CCSD)",
        )


class OpenReviewNotesSearchOptions(_Options):
    term: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=100)
    source: Literal["forum", "reply"] = "forum"
    type: Literal["terms", "all"] = "terms"


class OpenReviewVenueOptions(_Options):
    id: str = Field(
        min_length=2,
        max_length=160,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$",
        description="OpenReview group id, e.g. ICLR.cc/2025/Conference.",
    )


def _openreview_value(content: dict[str, JsonValue], key: str) -> JsonValue | None:
    entry = content.get(key)
    if isinstance(entry, dict):
        return entry.get("value")
    return entry


def _openreview_record(note: dict[str, JsonValue]) -> dict[str, JsonValue]:
    source_id = _text(note.get("id")) or ""
    forum = _text(note.get("forum")) or source_id
    content = optional_object(note.get("content")) or {}
    published = _epoch_ms(note.get("pdate")) or _epoch_ms(note.get("cdate"))
    return {
        "id": source_id,
        "forum": forum,
        "title": _text(_openreview_value(content, "title")),
        "authors": cast(JsonValue, _texts(_openreview_value(content, "authors"))),
        "venue": _text(_openreview_value(content, "venue")),
        "venue_id": _text(_openreview_value(content, "venueid")),
        "published": published.isoformat() if published else None,
        "url": f"https://openreview.net/forum?id={forum}",
        "pdf": _text(_openreview_value(content, "pdf")),
        "license": _text(note.get("license")),
        "abstract": _text(_openreview_value(content, "abstract")),
    }


def _openreview_primitive(record: dict[str, JsonValue]) -> Publication:
    source_id = _text(record.get("id")) or "unknown"
    labels = [text for key in ("venue",) if (text := _text(record.get(key)))]
    return _publication(
        "openreview",
        source_id,
        _text(record.get("title")) or source_id,
        url=_text(record.get("url")),
        summary=_text(record.get("abstract")),
        authors=_texts(record.get("authors")),
        venue=_text(record.get("venue")),
        published_at=_datetime(record.get("published")),
        identifiers={"openreview": source_id, "forum": _text(record.get("forum")) or source_id},
        labels=labels,
        attributes={"license": record.get("license"), "pdf": record.get("pdf")},
    )


class OpenReviewAdapter(SourceAdapter):
    provider_id = "openreview"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OpenReview",
            description="Search public OpenReview notes and read one venue group.",
            homepage="https://openreview.net",
            license="OpenReview public API; each note carries its own licence",
            attribution="OpenReview",
            capabilities=(
                CapabilityDescriptor(
                    id="notes.search",
                    summary="Search public OpenReview submissions and peer review discussions.",
                    input_model=OpenReviewNotesSearchOptions,
                ),
                CapabilityDescriptor(
                    id="venues.get",
                    summary="Fetch one OpenReview venue group by group id.",
                    input_model=OpenReviewVenueOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"notes.search", "venues.get"}

    async def execute(
        self,
        capability_id: str,
        options: BaseModel,
        *,
        request_id: str,
    ) -> AdapterResult:
        if capability_id == "notes.search":
            return await self._search(options)
        if capability_id == "venues.get":
            return await self._get_venue(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, OpenReviewNotesSearchOptions)
        result = await self._http.get(
            "https://api2.openreview.net/notes/search",
            allowed_hosts=OPENREVIEW_HOSTS,
            params={
                "term": options.term,
                "type": options.type,
                "source": options.source,
                "limit": options.limit,
                "offset": (options.page - 1) * options.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="OpenReview response")
        records = [
            _openreview_record(as_object(item)) for item in as_list(payload.get("notes")) or []
        ]
        return _search_result(
            query=options.term,
            records=records,
            primitives=[_openreview_primitive(record) for record in records],
            total=optional_int(payload.get("count")),
            page=options.page,
            limit=options.limit,
            source_url=result.url,
            license_text="OpenReview public API; each note carries its own licence",
            attribution="OpenReview",
        )

    async def _get_venue(self, options: BaseModel) -> AdapterResult:
        assert isinstance(options, OpenReviewVenueOptions)
        result = await self._http.get(
            "https://api2.openreview.net/groups",
            allowed_hosts=OPENREVIEW_HOSTS,
            params={"id": options.id},
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"OpenReview venue not found: {options.id}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="OpenReview response")
        groups = as_list(payload.get("groups")) or []
        if not groups:
            raise ResourceNotFound(f"OpenReview venue not found: {options.id}")
        group = as_object(groups[0])
        group_id = _text(group.get("id")) or options.id
        created = _epoch_ms(group.get("cdate"))
        website = _text(group.get("web")) or f"https://openreview.net/group?id={group_id}"
        members = _texts(group.get("members"))
        record: dict[str, JsonValue] = {
            "id": group_id,
            "created": created.isoformat() if created else None,
            "website": website,
            "members": cast(JsonValue, members),
            "parent": _text(group.get("parent")),
        }
        primitive = Organization(
            id=f"openreview:{group_id}",
            provider=self.provider_id,
            title=group_id,
            name=group_id,
            website=website,
            description=f"OpenReview venue group with {len(members)} listed members",
            identifiers={"openreview_group": group_id},
            attributes={"members": members},
        )
        return AdapterResult(
            data={"venue": record},
            source_urls=[result.url],
            primitives=[primitive],
            license="OpenReview public API; each note carries its own licence",
            attribution="OpenReview",
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        DOAJAdapter(http),
        HALAdapter(http),
        NTRSAdapter(http),
        OpenAlexAdapter(http),
        OpenReviewAdapter(http),
    ]
