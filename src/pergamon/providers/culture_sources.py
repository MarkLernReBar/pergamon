from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    parse_datetime,
    primitive_id,
    string_value,
    text_value,
)
from pergamon.primitives import Document, Primitive, Publication
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list as require_list
from pergamon.providers.utils import as_object, optional_int, unread_note

OPENLIBRARY_HOSTS = ("openlibrary.org",)
INTERNETARCHIVE_HOSTS = ("archive.org", "web.archive.org")
LOC_HOSTS = ("www.loc.gov",)
ARTIC_HOSTS = ("api.artic.edu",)
CLEVELANDART_HOSTS = ("openaccess-api.clevelandart.org",)

LOC_COLLECTIONS = ("books", "manuscripts", "maps", "notated-music", "photos")


class _Options(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchOptions(_Options):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=1, ge=1, le=500)


class LocSearchOptions(SearchOptions):
    collection: Literal["books", "manuscripts", "maps", "notated-music", "photos"] = "books"


class WorkOptions(_Options):
    work_id: str = Field(pattern=r"^(?:/works/)?OL[0-9]{1,12}W$", max_length=40)


class ArchiveItemOptions(_Options):
    identifier: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")


class ArchiveCapturesOptions(_Options):
    url: str = Field(min_length=1, max_length=500, pattern=r"^[^\s]+$")
    limit: int = Field(default=20, ge=1, le=100)


class LocItemOptions(_Options):
    item_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")


class ArtworkOptions(_Options):
    artwork_id: int = Field(ge=1, le=99_999_999)


class ClevelandArtworkOptions(_Options):
    artwork_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def _text_items(value: JsonValue | None, limit: int) -> list[str]:
    values: list[JsonValue] = value if isinstance(value, list) else [value]
    return [text for item in values if (text := text_value(item))][:limit]


def _facet_terms(value: JsonValue | None, limit: int) -> list[str]:
    """LoC and other feeds return facets either as strings or as name-to-URL maps."""
    entries: list[JsonValue] = value if isinstance(value, list) else [value]
    terms: list[str] = []
    for entry in entries:
        text = text_value(entry)
        if text:
            terms.append(text)
        elif (mapping := as_dict(entry)) is not None:
            terms.extend(str(name) for name in mapping)
    return terms[:limit]


def _first_text(value: JsonValue | None) -> str | None:
    if isinstance(value, list):
        return next((text for item in value if (text := text_value(item))), None)
    return text_value(value)


def _record_url(base: str, key: str) -> str:
    return f"{base}{key}" if key.startswith("/") else f"{base}/{key}"


def _next_cursor(
    page: int, limit: int, count: int, total: int | None, *, trust_total: bool = True
) -> str | None:
    if trust_total and total is not None:
        return str(page + 1) if page * limit < total else None
    return str(page + 1) if count == limit else None


def _page(
    options: SearchOptions, count: int, total: int | None, *, trust_total: bool = True
) -> Page:
    return Page(
        next_cursor=_next_cursor(
            options.page, options.limit, count, total, trust_total=trust_total
        ),
        total=total,
    )




def _item(
    *,
    item_id: str,
    title: str,
    creators: list[str],
    date_text: str | None,
    url: str,
    kind: str,
    subjects: list[str],
    identifiers: dict[str, str],
) -> dict[str, JsonValue]:
    item: dict[str, JsonValue] = {
        "id": item_id,
        "title": title,
        "creators": cast(JsonValue, creators),
        "date": date_text,
        "url": url,
        "kind": kind,
        "identifiers": cast(JsonValue, identifiers),
    }
    if subjects:
        item["subjects"] = cast(JsonValue, subjects)
    return item


_ITEM_KEYS = frozenset(
    {"id", "title", "creators", "date", "url", "kind", "subjects", "identifiers"}
)


def _document(item: dict[str, JsonValue], *, provider: str) -> Document:
    identifiers = as_dict(item.get("identifiers")) or {}
    attributes = {
        key: value for key, value in item.items() if key not in _ITEM_KEYS and value is not None
    }
    if display := text_value(item.get("date")):
        attributes["date_display"] = display
    return Document(
        id=primitive_id(provider, str(item["id"])),
        provider=provider,
        title=str(item["title"]),
        url=text_value(item.get("url")),
        document_type=text_value(item.get("kind")),
        authors=_text_items(item.get("creators"), 10),
        labels=_text_items(item.get("subjects"), 10),
        published_at=parse_datetime(item.get("date")),
        identifiers={key: str(value) for key, value in identifiers.items()},
        attributes=attributes,
    )


class OpenLibraryAdapter(SourceAdapter):
    provider_id = "openlibrary"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"books.search", "works.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Library",
            description="Search the Open Library book catalog and read work-level metadata.",
            homepage="https://openlibrary.org",
            license=(
                "Internet Archive Open Library metadata; Internet Archive asserts no new "
                "rights, per-edition availability and rights vary"
            ),
            attribution="Open Library (Internet Archive)",
            capabilities=(
                CapabilityDescriptor(
                    id="books.search",
                    summary="Search Open Library works by free text.",
                    input_model=SearchOptions,
                ),
                CapabilityDescriptor(
                    id="works.get",
                    summary="Read one Open Library work by work id (for example OL35623W).",
                    input_model=WorkOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "books.search":
            return await self._search(cast(SearchOptions, options))
        if capability_id == "works.get":
            return await self._get(cast(WorkOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: SearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://openlibrary.org/search.json",
            allowed_hosts=OPENLIBRARY_HOSTS,
            params={
                "q": options.query,
                "limit": options.limit,
                "page": options.page,
                "fields": "key,title,author_name,first_publish_year,edition_count,subject",
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Open Library search response")
        docs = require_list(payload.get("docs"), context="Open Library docs")
        total = optional_int(payload.get("numFound"))
        items: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for value in docs:
            record = as_object(value, context="Open Library doc")
            key = text_value(record.get("key"))
            if key is None:
                raise UpstreamError("Open Library returned a doc without a work key")
            work_id = key.removeprefix("/works/")
            title = text_value(record.get("title")) or work_id
            url = _record_url("https://openlibrary.org", key)
            subjects = _text_items(record.get("subject"), 10)
            item = _item(
                item_id=work_id,
                title=title,
                creators=_text_items(record.get("author_name"), 8),
                date_text=string_value(record.get("first_publish_year")),
                url=url,
                kind="book",
                subjects=subjects,
                identifiers={"openlibrary_work": work_id},
            )
            year = optional_int(record.get("first_publish_year"))
            edition_count = optional_int(record.get("edition_count"))
            if year is not None:
                item["first_publish_year"] = year
            if edition_count is not None:
                item["edition_count"] = edition_count
            items.append(item)
            primitives.append(
                Publication(
                    id=primitive_id(self.provider_id, work_id),
                    provider=self.provider_id,
                    title=title,
                    url=url,
                    authors=_text_items(record.get("author_name"), 8),
                    labels=subjects,
                    published_at=parse_datetime(year),
                    identifiers={"openlibrary_work": work_id},
                    attributes={
                        key_: value_
                        for key_, value_ in (
                            ("first_publish_year", year),
                            ("date_display", item["date"]),
                            ("edition_count", edition_count),
                        )
                        if value_ is not None
                    },
                )
            )
        data: dict[str, JsonValue] = {
            "query": options.query,
            "items": cast(JsonValue, items),
            "count": len(items),
            "total": total,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=_page(options, len(items), total),
            primitives=primitives,
            cache_ttl_seconds=3600,
        )

    async def _get(self, options: WorkOptions) -> AdapterResult:
        work_id = options.work_id.removeprefix("/works/")
        url = f"https://openlibrary.org/works/{quote(work_id, safe='')}.json"
        result = await self._http.get(url, allowed_hosts=OPENLIBRARY_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"Open Library work not found: {work_id}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="Open Library work response")
        if not record.get("title") and not record.get("key"):
            raise UpstreamError("Open Library work could not be read")
        title = text_value(record.get("title")) or work_id
        author_keys: list[str] = []
        for entry in as_list(record.get("authors")) or []:
            author = as_dict((as_dict(entry) or {}).get("author")) or {}
            key = text_value(author.get("key"))
            if key:
                author_keys.append(key.removeprefix("/authors/"))
        subjects = _text_items(record.get("subjects"), 20)
        item = _item(
            item_id=work_id,
            title=title,
            creators=[],
            date_text=text_value(record.get("first_publish_date")),
            url=f"https://openlibrary.org/works/{work_id}",
            kind="book",
            subjects=subjects,
            identifiers={"openlibrary_work": work_id},
        )
        item["author_keys"] = cast(JsonValue, author_keys)
        data: dict[str, JsonValue] = {"item": cast(JsonValue, item)}
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=[
                Publication(
                    id=primitive_id(self.provider_id, work_id),
                    provider=self.provider_id,
                    title=title,
                    url=f"https://openlibrary.org/works/{work_id}",
                    labels=subjects,
                    published_at=parse_datetime(item.get("date")),
                    identifiers={"openlibrary_work": work_id},
                    attributes={
                        "author_keys": cast(JsonValue, author_keys),
                        "date_display": item["date"],
                    },
                )
            ],
            cache_ttl_seconds=86_400,
        )


class InternetArchiveAdapter(SourceAdapter):
    provider_id = "internetarchive"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"items.search", "items.get", "captures.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Internet Archive",
            description=(
                "Search public Internet Archive item metadata, read one item record, "
                "or list historical web captures through the Wayback CDX API."
            ),
            homepage="https://archive.org",
            license=(
                "Internet Archive item metadata; Internet Archive asserts no new rights, "
                "per-item licenses and access status vary"
            ),
            attribution="Internet Archive",
            capabilities=(
                CapabilityDescriptor(
                    id="items.search",
                    summary="Search public Internet Archive item metadata (Lucene query syntax).",
                    input_model=SearchOptions,
                ),
                CapabilityDescriptor(
                    id="items.get",
                    summary="Read metadata for one Internet Archive item by identifier.",
                    input_model=ArchiveItemOptions,
                ),
                CapabilityDescriptor(
                    id="captures.search",
                    summary="List Wayback Machine captures for a URL or hostname.",
                    input_model=ArchiveCapturesOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "items.search":
            return await self._search(cast(SearchOptions, options))
        if capability_id == "items.get":
            return await self._get(cast(ArchiveItemOptions, options))
        if capability_id == "captures.search":
            return await self._captures(cast(ArchiveCapturesOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _captures(self, options: ArchiveCapturesOptions) -> AdapterResult:
        result = await self._http.get(
            "https://web.archive.org/cdx/search/cdx",
            allowed_hosts=("web.archive.org",),
            params={
                "url": options.url,
                "output": "json",
                "limit": options.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        rows = require_list(result.json(), context="Internet Archive captures")
        headers: list[str] = []
        if rows:
            headers = [str(value) for value in require_list(rows[0], context="captures header")]
            if "timestamp" not in headers or "original" not in headers:
                raise UpstreamError("Internet Archive changed the columns of its capture list")
            rows = rows[1:]
        captures: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for raw in rows:
            if not isinstance(raw, list) or len(raw) != len(headers):
                continue
            capture = {key: value for key, value in zip(headers, raw, strict=True)}
            captures.append(capture)
            original = str(capture.get("original") or options.url)
            timestamp = str(capture.get("timestamp") or "")
            parsed_at = None
            if len(timestamp) >= 8 and timestamp[:8].isdigit():
                try:
                    parsed_at = datetime.strptime(timestamp[:8], "%Y%m%d").replace(tzinfo=UTC)
                except ValueError:
                    parsed_at = None
            primitives.append(
                Document(
                    id=primitive_id(self.provider_id, "cdx", timestamp or "capture", original),
                    provider=self.provider_id,
                    title=f"{original} at {timestamp}"[:300],
                    url=original if original.startswith(("http://", "https://")) else None,
                    document_type="web_archive_capture",
                    identifiers={
                        key: value
                        for key, value in (
                            ("timestamp", timestamp),
                            ("original", original),
                            ("status_code", str(capture.get("statuscode") or "")),
                            ("digest", str(capture.get("digest") or "")),
                        )
                        if value
                    },
                    published_at=parsed_at,
                    attributes=dict(capture),
                )
            )
        return AdapterResult(
            data={
                "url": options.url,
                "captures": cast(JsonValue, captures),
                "count": len(captures),
                **unread_note(len(rows) - len(captures), len(rows), context="the capture list"),
            },
            source_urls=[result.url],
            page=Page(total=None),
            primitives=primitives,
            cache_ttl_seconds=3600,
        )

    @staticmethod
    def _item_from_metadata(metadata: dict[str, JsonValue]) -> dict[str, JsonValue]:
        identifier = text_value(metadata.get("identifier"))
        if identifier is None:
            raise UpstreamError("Internet Archive metadata has no identifier")
        subjects = _text_items(metadata.get("subject"), 10)
        creators = _text_items(metadata.get("creator"), 8)
        date_text = text_value(metadata.get("date"))
        item = _item(
            item_id=identifier,
            title=_first_text(metadata.get("title")) or identifier,
            creators=creators,
            date_text=date_text,
            url=f"https://archive.org/details/{identifier}",
            kind=_first_text(metadata.get("mediatype")) or "item",
            subjects=subjects,
            identifiers={"internet_archive": identifier},
        )
        description = _first_text(metadata.get("description"))
        if description:
            item["description"] = description[:1000]
        publicdate = text_value(metadata.get("publicdate"))
        if publicdate:
            item["publicdate"] = publicdate
        license_url = text_value(metadata.get("licenseurl"))
        if license_url:
            item["license_url"] = license_url
        collections = _text_items(metadata.get("collection"), 10)
        if collections:
            item["collections"] = cast(JsonValue, collections)
        return item

    async def _search(self, options: SearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://archive.org/advancedsearch.php",
            allowed_hosts=INTERNETARCHIVE_HOSTS,
            params={
                "q": options.query,
                "fl": "identifier,title,creator,date,mediatype,subject,collection",
                "rows": options.limit,
                "page": options.page,
                "output": "json",
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Internet Archive search response")
        response = as_object(payload.get("response"), context="Internet Archive response body")
        docs = require_list(response.get("docs"), context="Internet Archive docs")
        total = optional_int(response.get("numFound"))
        items = [
            self._item_from_metadata(as_object(doc, context="Internet Archive doc"))
            for doc in docs
        ]
        primitives: list[Primitive] = [
            _document(item, provider=self.provider_id) for item in items
        ]
        data: dict[str, JsonValue] = {
            "query": options.query,
            "items": cast(JsonValue, items),
            "count": len(items),
            "total": total,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=_page(options, len(items), total),
            primitives=primitives,
            cache_ttl_seconds=3600,
        )

    async def _get(self, options: ArchiveItemOptions) -> AdapterResult:
        url = f"https://archive.org/metadata/{quote(options.identifier, safe='')}"
        result = await self._http.get(url, allowed_hosts=INTERNETARCHIVE_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"Internet Archive item not found: {options.identifier}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Internet Archive metadata response")
        # The archive answers an unknown identifier with an empty object.
        if not payload:
            raise ResourceNotFound(f"Internet Archive item not found: {options.identifier}")
        metadata = as_object(payload.get("metadata"), context="Internet Archive item metadata")
        item = self._item_from_metadata(metadata)
        data: dict[str, JsonValue] = {"item": cast(JsonValue, item)}
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=[_document(item, provider=self.provider_id)],
            cache_ttl_seconds=86_400,
        )


class LocAdapter(SourceAdapter):
    provider_id = "loc"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"items.search", "items.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Library of Congress",
            description=(
                "Search Library of Congress digital collections by division and read item records."
            ),
            homepage="https://www.loc.gov",
            license=(
                "Library of Congress metadata; most loc.gov content is a U.S. Government work "
                "in the public domain, individual items may carry third-party rights"
            ),
            attribution="Library of Congress",
            capabilities=(
                CapabilityDescriptor(
                    id="items.search",
                    summary=(
                        "Search one LoC division (books, manuscripts, maps, notated-music, photos)."
                    ),
                    input_model=LocSearchOptions,
                ),
                CapabilityDescriptor(
                    id="items.get",
                    summary="Read one loc.gov item record by item id (for example 2023871300).",
                    input_model=LocItemOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "items.search":
            return await self._search(cast(LocSearchOptions, options))
        if capability_id == "items.get":
            return await self._get(cast(LocItemOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    @staticmethod
    def _item_from_result(record: dict[str, JsonValue]) -> dict[str, JsonValue]:
        raw_id = _first_text(record.get("id"))
        if raw_id is None:
            raise UpstreamError("Library of Congress result has no item id")
        item_id = raw_id.rstrip("/").rsplit("/", 1)[-1]
        detail = as_dict(record.get("item")) or {}
        url = text_value(record.get("url")) or f"https://www.loc.gov/item/{item_id}/"
        date_text = text_value(record.get("date")) or text_value(detail.get("date"))
        formats = _text_items(record.get("original_format"), 4)
        item = _item(
            item_id=item_id,
            title=_first_text(record.get("title")) or _first_text(detail.get("title")) or item_id,
            creators=_facet_terms(detail.get("contributors"), 8)
            or _facet_terms(record.get("contributor"), 8),
            date_text=date_text,
            url=url,
            kind=formats[0] if formats else "item",
            subjects=_facet_terms(detail.get("subjects"), 10)
            or _facet_terms(record.get("subject"), 10),
            identifiers={"loc_item": item_id},
        )
        if formats:
            item["formats"] = cast(JsonValue, formats)
        restricted = record.get("access_restricted")
        if isinstance(restricted, bool):
            item["access_restricted"] = restricted
        return item

    async def _search(self, options: LocSearchOptions) -> AdapterResult:
        url = f"https://www.loc.gov/{options.collection}/"
        result = await self._http.get(
            url,
            allowed_hosts=LOC_HOSTS,
            params={
                "q": options.query,
                "fo": "json",
                "at": "results,pagination",
                "c": options.limit,
                "sp": options.page,
            },
            timeout_seconds=45.0,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Library of Congress search response")
        results = require_list(payload.get("results"), context="Library of Congress results")
        pagination = as_dict(payload.get("pagination")) or {}
        total = optional_int(pagination.get("total"))
        items = [
            self._item_from_result(as_object(entry, context="LoC result"))
            for entry in results
        ]
        data: dict[str, JsonValue] = {
            "collection": options.collection,
            "query": options.query,
            "items": cast(JsonValue, items),
            "count": len(items),
            "total": total,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=_page(options, len(items), total),
            primitives=[_document(item, provider=self.provider_id) for item in items],
            cache_ttl_seconds=3600,
        )

    async def _get(self, options: LocItemOptions) -> AdapterResult:
        url = f"https://www.loc.gov/item/{quote(options.item_id, safe='')}/"
        result = await self._http.get(
            url,
            allowed_hosts=LOC_HOSTS,
            params={"fo": "json", "at": "item,resources,id"},
            timeout_seconds=45.0,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Library of Congress item not found: {options.item_id}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Library of Congress item response")
        detail = as_object(payload.get("item"), context="Library of Congress item")
        if not detail:
            raise UpstreamError(f"Library of Congress sent an empty item: {options.item_id}")
        date_text = text_value(detail.get("date"))
        genres = _facet_terms(detail.get("genre"), 4)
        formats = _facet_terms(detail.get("format"), 4)
        item = _item(
            item_id=options.item_id,
            title=_first_text(detail.get("title")) or options.item_id,
            creators=_facet_terms(detail.get("contributor_names"), 10)
            or _facet_terms(detail.get("contributors"), 10),
            date_text=date_text,
            url=f"https://www.loc.gov/item/{options.item_id}/",
            kind=(genres or formats or ["item"])[0],
            subjects=_facet_terms(detail.get("subjects"), 20)
            or _facet_terms(detail.get("subject"), 20),
            identifiers={"loc_item": options.item_id},
        )
        for key, field in (
            ("notes", "notes"),
            ("repository", "repository"),
            ("genre", "genre"),
            ("language", "language"),
            ("published", "created_published"),
        ):
            values = _facet_terms(detail.get(field), 10)
            if values:
                item[key] = cast(JsonValue, values)
        resources = [
            link
            for entry in (as_list(payload.get("resources")) or [])
            if (link := text_value((as_dict(entry) or {}).get("url")))
        ]
        if resources:
            item["resource_urls"] = cast(JsonValue, resources)
        data: dict[str, JsonValue] = {"item": cast(JsonValue, item)}
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=[_document(item, provider=self.provider_id)],
            cache_ttl_seconds=86_400,
        )


class ArticAdapter(SourceAdapter):
    provider_id = "artic"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"artworks.search", "artworks.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Art Institute of Chicago",
            description="Search the Art Institute of Chicago public collection API.",
            homepage="https://api.artic.edu/docs/",
            license="CC0 1.0 for collection data; artwork descriptions CC BY 4.0",
            attribution="Art Institute of Chicago",
            capabilities=(
                CapabilityDescriptor(
                    id="artworks.search",
                    summary="Search Art Institute of Chicago artworks by free text.",
                    input_model=SearchOptions,
                ),
                CapabilityDescriptor(
                    id="artworks.get",
                    summary=(
                        "Read one Chicago artwork by numeric API ID, including its museum "
                        "accession (reference) number when published."
                    ),
                    input_model=ArtworkOptions,
                ),
            ),
        )

    ARTWORK_FIELDS = (
        "id,main_reference_number,title,date_display,artist_title,artist_display,department_title,"
        "classification_title,medium_display,place_of_origin,is_public_domain,"
        "subject_titles,artwork_type_title"
    )

    @staticmethod
    def _item_from_record(record: dict[str, JsonValue]) -> dict[str, JsonValue]:
        artwork_id = optional_int(record.get("id"))
        if artwork_id is None:
            raise UpstreamError("Art Institute artwork has no numeric id")
        artist = text_value(record.get("artist_display")) or text_value(record.get("artist_title"))
        identifiers = {"artic_artwork": str(artwork_id)}
        if reference := text_value(record.get("main_reference_number")):
            identifiers["artic_accession"] = reference
        classification = text_value(record.get("classification_title"))
        date_text = text_value(record.get("date_display"))
        item = _item(
            item_id=str(artwork_id),
            title=text_value(record.get("title")) or f"Artwork {artwork_id}",
            creators=[artist] if artist else [],
            date_text=date_text,
            url=f"https://www.artic.edu/artworks/{artwork_id}",
            kind="artwork",
            subjects=_text_items(record.get("subject_titles"), 10),
            identifiers=identifiers,
        )
        if classification:
            item["classification"] = classification
        for key, field in (
            ("department", "department_title"),
            ("artwork_type", "artwork_type_title"),
            ("medium", "medium_display"),
            ("place_of_origin", "place_of_origin"),
        ):
            text = text_value(record.get(field))
            if text:
                item[key] = text
        public_domain = record.get("is_public_domain")
        if isinstance(public_domain, bool):
            item["public_domain"] = public_domain
        return item

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "artworks.search":
            return await self._search(cast(SearchOptions, options))
        if capability_id == "artworks.get":
            return await self._get(cast(ArtworkOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: SearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.artic.edu/api/v1/artworks/search",
            allowed_hosts=ARTIC_HOSTS,
            params={
                "q": options.query,
                "limit": options.limit,
                "page": options.page,
                "fields": self.ARTWORK_FIELDS,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Art Institute search response")
        records = require_list(payload.get("data"), context="Art Institute data")
        items = [
            self._item_from_record(as_object(record, context="Art Institute artwork"))
            for record in records
        ]
        index_total = optional_int((as_dict(payload.get("pagination")) or {}).get("total"))
        data: dict[str, JsonValue] = {
            "query": options.query,
            "items": cast(JsonValue, items),
            "count": len(items),
            "total": None,
        }
        # The Art Institute total counts the whole index, not the text hit set.
        if index_total is not None:
            data["index_total"] = index_total
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=_page(options, len(items), None),
            primitives=[_document(item, provider=self.provider_id) for item in items],
            cache_ttl_seconds=3600,
        )

    async def _get(self, options: ArtworkOptions) -> AdapterResult:
        artwork_id = str(options.artwork_id)
        url = f"https://api.artic.edu/api/v1/artworks/{artwork_id}"
        result = await self._http.get(
            url,
            allowed_hosts=ARTIC_HOSTS,
            params={"fields": self.ARTWORK_FIELDS},
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Art Institute artwork not found: {artwork_id}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Art Institute artwork response")
        record = as_object(payload.get("data"), context="Art Institute artwork")
        if not record:
            raise UpstreamError(f"Art Institute sent an empty artwork: {artwork_id}")
        item = self._item_from_record(record)
        data: dict[str, JsonValue] = {"item": cast(JsonValue, item)}
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=[_document(item, provider=self.provider_id)],
            cache_ttl_seconds=86_400,
        )


class ClevelandArtAdapter(SourceAdapter):
    provider_id = "clevelandart"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"artworks.search", "artworks.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Cleveland Museum of Art",
            description="Search the Cleveland Museum of Art open-access collection API.",
            homepage="https://openaccess-api.clevelandart.org/",
            license="CC0 1.0 dataset; per-record share_license_status marks image rights",
            attribution="Cleveland Museum of Art",
            capabilities=(
                CapabilityDescriptor(
                    id="artworks.search",
                    summary="Search Cleveland Museum of Art artworks by free text.",
                    input_model=SearchOptions,
                ),
                CapabilityDescriptor(
                    id="artworks.get",
                    summary="Read one Cleveland artwork by numeric id or accession number.",
                    input_model=ClevelandArtworkOptions,
                ),
            ),
        )

    @staticmethod
    def _item_from_record(record: dict[str, JsonValue]) -> dict[str, JsonValue]:
        record_id = optional_int(record.get("id"))
        accession = text_value(record.get("accession_number"))
        if record_id is None and accession is None:
            raise UpstreamError("Cleveland artwork has neither id nor accession number")
        item_id = accession or str(record_id)
        creators = [
            name
            for entry in (as_list(record.get("creators")) or [])
            if (name := text_value((as_dict(entry) or {}).get("description")))
        ]
        url = text_value(record.get("url")) or (
            f"https://clevelandart.org/art/{quote(item_id, safe='')}"
        )
        item = _item(
            item_id=item_id,
            title=text_value(record.get("title")) or item_id,
            creators=creators[:8],
            date_text=text_value(record.get("creation_date")),
            url=url,
            kind="artwork",
            subjects=[],
            identifiers={"cleveland_accession": item_id}
            | ({"cleveland_athena_id": str(record_id)} if record_id is not None else {}),
        )
        culture = _text_items(record.get("culture"), 5)
        if culture:
            item["culture"] = cast(JsonValue, culture)
        object_type = text_value(record.get("type"))
        if object_type:
            item["object_type"] = object_type
        for key, field in (
            ("department", "department"),
            ("technique", "technique"),
            ("license_status", "share_license_status"),
        ):
            text = text_value(record.get(field))
            if text:
                item[key] = text
        earliest = optional_int(record.get("creation_date_earliest"))
        latest = optional_int(record.get("creation_date_latest"))
        if earliest is not None:
            item["creation_date_earliest"] = earliest
        if latest is not None:
            item["creation_date_latest"] = latest
        return item

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "artworks.search":
            return await self._search(cast(SearchOptions, options))
        if capability_id == "artworks.get":
            return await self._get(cast(ClevelandArtworkOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: SearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://openaccess-api.clevelandart.org/api/artworks/",
            allowed_hosts=CLEVELANDART_HOSTS,
            params={
                "q": options.query,
                "limit": options.limit,
                "skip": (options.page - 1) * options.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Cleveland search response")
        records = require_list(payload.get("data"), context="Cleveland data")
        total = optional_int((as_dict(payload.get("info")) or {}).get("total"))
        items = [
            self._item_from_record(as_object(record, context="Cleveland artwork"))
            for record in records
        ]
        data: dict[str, JsonValue] = {
            "query": options.query,
            "items": cast(JsonValue, items),
            "count": len(items),
            "total": total,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            page=_page(options, len(items), total),
            primitives=[_document(item, provider=self.provider_id) for item in items],
            cache_ttl_seconds=3600,
        )

    async def _get(self, options: ClevelandArtworkOptions) -> AdapterResult:
        url = (
            "https://openaccess-api.clevelandart.org/api/artworks/"
            f"{quote(options.artwork_id, safe='')}"
        )
        result = await self._http.get(url, allowed_hosts=CLEVELANDART_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"Cleveland artwork not found: {options.artwork_id}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Cleveland artwork response")
        record = as_object(payload.get("data"), context="Cleveland artwork")
        if not record:
            raise UpstreamError(f"Cleveland sent an empty artwork: {options.artwork_id}")
        item = self._item_from_record(record)
        data: dict[str, JsonValue] = {"item": cast(JsonValue, item)}
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=[_document(item, provider=self.provider_id)],
            cache_ttl_seconds=86_400,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        OpenLibraryAdapter(http),
        InternetArchiveAdapter(http),
        LocAdapter(http),
        ArticAdapter(http),
        ClevelandArtAdapter(http),
    ]
