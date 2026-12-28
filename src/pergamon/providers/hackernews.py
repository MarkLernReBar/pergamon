from __future__ import annotations

import asyncio
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import (
    as_list,
    as_object,
    identified,
    if_read,
    optional_int,
    unread_note,
)

HN_HOSTS = ("hacker-news.firebaseio.com", "hn.algolia.com")


class FeedOptions(BaseModel):
    feed: Literal["top", "new", "best", "ask", "show", "job"] = "top"
    limit: int = Field(default=20, ge=1, le=100)


class ItemOptions(BaseModel):
    id: int = Field(ge=1)


class UserOptions(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_-]{2,64}$")


class SearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=300)
    tags: str = Field(default="story", pattern=r"^[a-z0-9_]+", max_length=40)
    limit: int = Field(default=20, ge=1, le=100)
    page: int = Field(default=0, ge=0, le=99)
    min_points: int | None = Field(default=None, ge=0, le=100_000)


class HackerNewsAdapter(SourceAdapter):
    provider_id = "hackernews"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Hacker News",
            description="Read public Hacker News feeds, items, users, and Algolia search.",
            homepage="https://news.ycombinator.com",
            license="Public API access; content rights remain with authors",
            attribution="Hacker News / Y Combinator",
            capabilities=(
                CapabilityDescriptor(
                    id="feed.list",
                    summary="List and hydrate stories from a public HN feed.",
                    input_model=FeedOptions,
                ),
                CapabilityDescriptor(
                    id="items.get",
                    summary="Get one HN item by id.",
                    input_model=ItemOptions,
                ),
                CapabilityDescriptor(
                    id="users.get",
                    summary="Get one public HN user by username.",
                    input_model=UserOptions,
                ),
                CapabilityDescriptor(
                    id="search",
                    summary="Search HN stories and comments through Algolia.",
                    input_model=SearchOptions,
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
        if capability_id == "feed.list":
            return await self._list_feed(cast(FeedOptions, options))
        if capability_id == "items.get":
            return await self._get_item(cast(ItemOptions, options))
        if capability_id == "users.get":
            return await self._get_user(cast(UserOptions, options))
        if capability_id == "search":
            return await self._search(cast(SearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _get_json(self, url: str) -> tuple[JsonValue, str, int]:
        result = await self._http.get(url, allowed_hosts=HN_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound("Hacker News resource not found")
        ensure_success(result, provider=self.provider_id)
        return result.json(), result.url, result.status_code

    async def _list_feed(self, options: FeedOptions) -> AdapterResult:
        payload, feed_url, status = await self._get_json(
            f"https://hacker-news.firebaseio.com/v0/{options.feed}stories.json"
        )
        ids = as_list(payload, context="HN feed")[: options.limit]
        item_ids: list[int] = []
        for value in ids:
            if isinstance(value, int) and not isinstance(value, bool):
                item_ids.append(value)
        fetched = await asyncio.gather(
            *(if_read(self._fetch_item(item_id)) for item_id in item_ids)
        )
        items = [pair for pair in fetched if pair is not None]
        return AdapterResult(
            data={
                "feed": options.feed,
                "items": [item for item, _ in items],
                **unread_note(len(ids) - len(items), len(ids), context="the Hacker News list"),
            },
            source_urls=[feed_url, *(url for _, url in items)],
            upstream_status=status,
            page=Page(next_cursor=None, total=len(item_ids)),
            attribution="Hacker News / Y Combinator",
        )

    async def _fetch_item(self, item_id: int) -> tuple[JsonValue, str] | None:
        result = await self._http.get(
            f"https://hacker-news.firebaseio.com/v0/item/{item_id}.json",
            allowed_hosts=HN_HOSTS,
        )
        if result.status_code == 404:
            return None
        ensure_success(result, provider=self.provider_id)
        payload = result.json()
        if payload is None:  # The answer for an item that was removed.
            return None
        item = as_object(payload, context="Hacker News item")
        return identified(item, "id", context="Hacker News item"), result.url

    async def _get_item(self, options: ItemOptions) -> AdapterResult:
        payload, url, status = await self._get_json(
            f"https://hacker-news.firebaseio.com/v0/item/{options.id}.json"
        )
        if payload is None:
            raise ResourceNotFound(f"Hacker News item not found: {options.id}")
        item = as_object(payload, context="Hacker News item")
        return AdapterResult(
            data={"item": identified(item, "id", context="Hacker News item")},
            source_urls=[url],
            upstream_status=status,
            attribution="Hacker News / Y Combinator",
        )

    async def _get_user(self, options: UserOptions) -> AdapterResult:
        payload, url, status = await self._get_json(
            f"https://hacker-news.firebaseio.com/v0/user/{options.username}.json"
        )
        if payload is None:
            raise ResourceNotFound(f"Hacker News user not found: {options.username}")
        user = as_object(payload, context="Hacker News user")
        return AdapterResult(
            data={"user": identified(user, "id", context="Hacker News user")},
            source_urls=[url],
            upstream_status=status,
            attribution="Hacker News / Y Combinator",
        )

    async def _search(self, options: SearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "query": options.query,
            "tags": options.tags,
            "hitsPerPage": options.limit,
            "page": options.page,
        }
        if options.min_points is not None:
            params["numericFilters"] = f"points>={options.min_points}"
        result = await self._http.get(
            "https://hn.algolia.com/api/v1/search",
            allowed_hosts=HN_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="HN Algolia response")
        hits = as_list(payload.get("hits"), context="HN Algolia hits")
        total = optional_int(payload.get("nbHits"))
        page_count = optional_int(payload.get("nbPages"))
        next_cursor = None
        if page_count is not None and options.page + 1 < page_count:
            next_cursor = str(options.page + 1)
        return AdapterResult(
            data={
                "query": options.query,
                "hits": hits,
                "count": len(hits),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="Hacker News / Y Combinator",
        )
