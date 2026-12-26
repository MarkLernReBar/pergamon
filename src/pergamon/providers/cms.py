from __future__ import annotations

from typing import Literal, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_allowed_url, ensure_success
from pergamon.primitive_utils import stable_id
from pergamon.primitives import Entity, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import (
    as_list,
    as_object,
    identified,
    optional_int,
    optional_object,
)


class WordPressPostsOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    query: str | None = Field(default=None, max_length=300)
    page: int = Field(default=1, ge=1, le=1_000)
    per_page: int = Field(default=20, ge=1, le=100)
    category_id: int | None = Field(default=None, ge=1)
    tag_id: int | None = Field(default=None, ge=1)


class WordPressPostOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    id: int = Field(ge=1)


class WordPressTermsOptions(BaseModel):
    site: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    taxonomy: Literal["categories", "tags"] = "categories"
    search: str | None = Field(default=None, max_length=200)
    page: int = Field(default=1, ge=1, le=1_000)
    per_page: int = Field(default=50, ge=1, le=100)


class WikipediaSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=10, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=10_000)
    language: str | None = Field(default=None, pattern=r"^[a-z-]{2,12}$")


class WikipediaPageOptions(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    summary_only: bool = True
    language: str | None = Field(default=None, pattern=r"^[a-z-]{2,12}$")


class WikidataSearchOptions(BaseModel):
    offset: int = Field(default=0, ge=0, le=10000)
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=10, ge=1, le=50)
    language: str = Field(default="en", pattern=r"^[a-z-]{2,12}$")


class WikidataEntityOptions(BaseModel):
    id: str = Field(pattern=r"^[Qq]\d+$")
    language: str = Field(default="en", pattern=r"^[a-z-]{2,12}$")


class WikidataSparqlOptions(BaseModel):
    query: str = Field(min_length=1, max_length=4000)


class WordPressAdapter(SourceAdapter):
    provider_id = "wordpress"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        super().__init__()

    def configured_options(self) -> dict[str, list[str]]:
        return {"site": sorted(self._settings.wordpress_sites)}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="WordPress sites",
            description="Read configured WordPress sites through their public REST API.",
            homepage="https://developer.wordpress.org/rest-api/",
            license="Site content terms apply; adapter is open source",
            attribution="WordPress site authors",
            capabilities=(
                CapabilityDescriptor(
                    id="posts.search",
                    summary="Search or list posts on a configured WordPress site.",
                    input_model=WordPressPostsOptions,
                ),
                CapabilityDescriptor(
                    id="posts.get",
                    summary="Get one WordPress post by id.",
                    input_model=WordPressPostOptions,
                ),
                CapabilityDescriptor(
                    id="pages.get",
                    summary="Get one WordPress page by id.",
                    input_model=WordPressPostOptions,
                ),
                CapabilityDescriptor(
                    id="pages.search",
                    summary="Search or list pages on a configured WordPress site.",
                    input_model=WordPressPostsOptions,
                ),
                CapabilityDescriptor(
                    id="terms.list",
                    summary="List WordPress categories or tags.",
                    input_model=WordPressTermsOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "posts.search":
            return await self._posts(cast(WordPressPostsOptions, options))
        if capability_id == "posts.get":
            post = cast(WordPressPostOptions, options)
            return await self._get(post.site, "posts", post.id)
        if capability_id == "pages.get":
            page = cast(WordPressPostOptions, options)
            return await self._get(page.site, "pages", page.id)
        if capability_id == "pages.search":
            return await self._pages(cast(WordPressPostsOptions, options))
        if capability_id == "terms.list":
            return await self._terms(cast(WordPressTermsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    def _site(self, site: str) -> tuple[str, tuple[str, ...]]:
        base = self._settings.wordpress_sites.get(site)
        if not base:
            raise InvalidOptions(f"Unknown configured WordPress site: {site}")
        base = base.rstrip("/")
        host = urlsplit(base).hostname
        if not host:
            raise InvalidOptions(f"Invalid configured WordPress site URL: {site}")
        ensure_allowed_url(base, (host,))
        return base, (host,)

    async def _posts(self, options: WordPressPostsOptions) -> AdapterResult:
        base, hosts = self._site(options.site)
        params: dict[str, str | int | float | bool | None] = {
            "page": options.page,
            "per_page": options.per_page,
        }
        if options.query:
            params["search"] = options.query
        if options.category_id:
            params["categories"] = options.category_id
        if options.tag_id:
            params["tags"] = options.tag_id
        result = await self._http.get(
            f"{base}/wp-json/wp/v2/posts",
            allowed_hosts=hosts,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        posts = as_list(result.json(), context="WordPress posts")
        total = self._header_int(result.header("x-wp-total"))
        total_pages = self._header_int(result.header("x-wp-totalpages"))
        next_cursor = None
        if total_pages is not None and options.page < total_pages:
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={
                "site": options.site,
                "posts": posts,
                "count": len(posts),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution=f"WordPress site: {options.site}",
        )

    async def _pages(self, options: WordPressPostsOptions) -> AdapterResult:
        base, hosts = self._site(options.site)
        params: dict[str, str | int | float | bool | None] = {
            "page": options.page,
            "per_page": options.per_page,
        }
        if options.query:
            params["search"] = options.query
        result = await self._http.get(
            f"{base}/wp-json/wp/v2/pages",
            allowed_hosts=hosts,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        pages = as_list(result.json(), context="WordPress pages")
        total = self._header_int(result.header("x-wp-total"))
        total_pages = self._header_int(result.header("x-wp-totalpages"))
        next_cursor = None
        if total_pages is not None and options.page < total_pages:
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={
                "site": options.site,
                "pages": pages,
                "count": len(pages),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution=f"WordPress site: {options.site}",
        )

    async def _get(self, site: str, resource: str, item_id: int) -> AdapterResult:
        base, hosts = self._site(site)
        result = await self._http.get(
            f"{base}/wp-json/wp/v2/{resource}/{item_id}",
            allowed_hosts=hosts,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"WordPress {resource} item not found: {item_id}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context=f"WordPress {resource}")
        return AdapterResult(
            data={resource[:-1]: identified(record, "id", context=f"WordPress {resource[:-1]}")},
            source_urls=[result.url],
            attribution=f"WordPress site: {site}",
        )

    async def _terms(self, options: WordPressTermsOptions) -> AdapterResult:
        base, hosts = self._site(options.site)
        params: dict[str, str | int | float | bool | None] = {
            "page": options.page,
            "per_page": options.per_page,
        }
        if options.search:
            params["search"] = options.search
        result = await self._http.get(
            f"{base}/wp-json/wp/v2/{options.taxonomy}",
            allowed_hosts=hosts,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        terms = as_list(result.json(), context="WordPress terms")
        total = self._header_int(result.header("x-wp-total"))
        total_pages = self._header_int(result.header("x-wp-totalpages"))
        next_cursor = None
        if total_pages is not None and options.page < total_pages:
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={
                "site": options.site,
                "taxonomy": options.taxonomy,
                "terms": terms,
                "count": len(terms),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution=f"WordPress site: {options.site}",
        )

    @staticmethod
    def _header_int(value: str | None) -> int | None:
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return None


class WikipediaAdapter(SourceAdapter):
    provider_id = "wikipedia"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Wikipedia",
            description="Search Wikipedia and read article extracts through the MediaWiki API.",
            homepage="https://www.wikipedia.org",
            license="CC BY-SA; media licenses vary by file",
            attribution="Wikipedia contributors",
            capabilities=(
                CapabilityDescriptor(
                    id="pages.search",
                    summary="Search Wikipedia pages and return extracts.",
                    input_model=WikipediaSearchOptions,
                ),
                CapabilityDescriptor(
                    id="pages.get",
                    summary="Get one Wikipedia page by title.",
                    input_model=WikipediaPageOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "pages.search":
            return await self._search(cast(WikipediaSearchOptions, options))
        if capability_id == "pages.get":
            return await self._get(cast(WikipediaPageOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    def _language(self, language: str | None) -> str:
        return language or self._settings.wikipedia_language

    async def _search(self, options: WikipediaSearchOptions) -> AdapterResult:
        language = self._language(options.language)
        result = await self._http.get(
            f"https://{language}.wikipedia.org/w/api.php",
            allowed_hosts=("*.wikipedia.org",),
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": options.query,
                "gsrlimit": options.limit,
                "gsroffset": options.offset,
                "prop": "extracts|info",
                "exintro": 1,
                "explaintext": 1,
                "inprop": "url",
                "format": "json",
                "formatversion": 2,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Wikipedia search")
        # A finished search without a match has no query part.
        no_match = payload.get("batchcomplete") is True and not payload.keys() & {"query", "error"}
        query = {} if no_match else as_object(payload.get("query"), context="Wikipedia query")
        pages = [] if no_match else as_list(query.get("pages"), context="Wikipedia pages")
        searchinfo = optional_object(query.get("searchinfo")) or {}
        total = optional_int(searchinfo.get("totalhits"))
        continuation = optional_object(payload.get("continue")) or {}
        next_offset = optional_int(continuation.get("gsroffset"))
        next_cursor = None
        if next_offset is not None:
            next_cursor = str(next_offset)
        elif len(pages) == options.limit:
            next_cursor = str(options.offset + options.limit)
        return AdapterResult(
            data={
                "query": options.query,
                "language": language,
                "pages": pages,
                "count": len(pages),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="Wikipedia contributors",
        )

    async def _get(self, options: WikipediaPageOptions) -> AdapterResult:
        language = self._language(options.language)
        params: dict[str, str | int | float | bool | None] = {
            "action": "query",
            "titles": options.title,
            "prop": "extracts|info",
            "explaintext": 1,
            "inprop": "url",
            "redirects": 1,
            "format": "json",
            "formatversion": 2,
        }
        if options.summary_only:
            params["exintro"] = 1
        result = await self._http.get(
            f"https://{language}.wikipedia.org/w/api.php",
            allowed_hosts=("*.wikipedia.org",),
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Wikipedia page")
        query = as_object(payload.get("query"), context="Wikipedia query")
        pages = as_list(query.get("pages"), context="Wikipedia pages")
        if not pages:
            raise ResourceNotFound(f"Wikipedia page not found: {options.title}")
        page = as_object(pages[0], context="Wikipedia page")
        if page.get("missing") is True or page.get("invalid") is True:
            raise ResourceNotFound(f"Wikipedia page not found: {options.title}")
        if not page.get("pageid"):
            raise UpstreamError(f"Wikipedia page could not be read: {options.title}")
        return AdapterResult(
            data={"page": page, "language": language},
            source_urls=[result.url],
            attribution="Wikipedia contributors",
        )


class WikidataAdapter(SourceAdapter):
    provider_id = "wikidata"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"sparql.query"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Wikidata",
            description=(
                "Search Wikidata entities, retrieve structured records, and run SPARQL queries."
            ),
            homepage="https://www.wikidata.org",
            license="CC0 structured data",
            attribution="Wikidata contributors",
            capabilities=(
                CapabilityDescriptor(
                    id="entities.search",
                    summary="Search Wikidata entities by label or alias.",
                    input_model=WikidataSearchOptions,
                ),
                CapabilityDescriptor(
                    id="entities.get",
                    summary="Get one Wikidata entity by Q id.",
                    input_model=WikidataEntityOptions,
                ),
                CapabilityDescriptor(
                    id="sparql.query",
                    summary="Run a read-only SPARQL query against Wikidata.",
                    input_model=WikidataSparqlOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "entities.search":
            return await self._search(cast(WikidataSearchOptions, options))
        if capability_id == "entities.get":
            return await self._get(cast(WikidataEntityOptions, options))
        if capability_id == "sparql.query":
            return await self._sparql(cast(WikidataSparqlOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: WikidataSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://www.wikidata.org/w/api.php",
            allowed_hosts=("www.wikidata.org",),
            params={
                "action": "wbsearchentities",
                "continue": options.offset,
                "search": options.query,
                "language": options.language,
                "format": "json",
                "limit": options.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Wikidata search")
        entities = as_list(payload.get("search"), context="Wikidata search results")
        searchinfo = as_object(payload.get("searchinfo"), context="Wikidata search info")
        total = optional_int(searchinfo.get("totalhits"))
        next_cursor = payload.get("search-continue")
        return AdapterResult(
            data={
                "query": options.query,
                "entities": entities,
                "count": len(entities),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(
                next_cursor=str(next_cursor) if isinstance(next_cursor, int) else None,
                total=total,
            ),
            license="CC0 structured data",
            attribution="Wikidata contributors",
        )

    async def _get(self, options: WikidataEntityOptions) -> AdapterResult:
        entity_id = options.id.upper()
        result = await self._http.get(
            "https://www.wikidata.org/w/api.php",
            allowed_hosts=("www.wikidata.org",),
            params={
                "action": "wbgetentities",
                "ids": entity_id,
                "format": "json",
                "languages": options.language,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Wikidata entity response")
        entities = as_object(payload.get("entities"), context="Wikidata entities")
        entity = entities.get(entity_id)
        if not isinstance(entity, dict):
            raise UpstreamError(f"Wikidata sent no answer for {entity_id}")
        if "missing" in entity:
            raise ResourceNotFound(f"Wikidata entity not found: {entity_id}")
        return AdapterResult(
            data={"entity": entity},
            source_urls=[result.url],
            license="CC0 structured data",
            attribution="Wikidata contributors",
        )

    async def _sparql(self, options: WikidataSparqlOptions) -> AdapterResult:
        result = await self._http.get(
            "https://query.wikidata.org/sparql",
            allowed_hosts=("query.wikidata.org",),
            params={"query": options.query, "format": "json"},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Wikidata SPARQL response")
        head = as_object(payload.get("head"), context="Wikidata SPARQL head")
        variables = [str(item) for item in (as_list(head.get("vars")) or [])]
        results = as_object(payload.get("results"), context="Wikidata SPARQL results")
        bindings = as_list(results.get("bindings"), context="Wikidata SPARQL bindings")
        primitives: list[Primitive] = []
        rows: list[dict[str, JsonValue]] = []
        for item in bindings:
            binding = as_object(item, context="Wikidata SPARQL binding")
            row = {key: value for key, value in binding.items()}
            rows.append(row)
            first = next(iter(row.values()), None)
            title = (
                str(first.get("value"))
                if isinstance(first, dict) and first.get("value")
                else "SPARQL row"
            )
            primitives.append(
                Entity(
                    id=stable_id(self.provider_id, row),
                    provider=self.provider_id,
                    title=title[:300],
                    name=title[:300],
                    entity_type="wikidata_sparql_row",
                    attributes={"binding": dict(row)},
                )
            )
        return AdapterResult(
            data={
                "variables": cast(JsonValue, variables),
                "bindings": cast(JsonValue, rows),
                "count": len(rows),
            },
            source_urls=[result.url],
            license="CC0 structured data",
            attribution="Wikidata contributors",
            primitives=primitives,
        )
