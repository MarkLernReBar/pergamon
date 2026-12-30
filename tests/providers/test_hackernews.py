from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.hackernews import FeedOptions, HackerNewsAdapter, SearchOptions


async def test_feed_hydrates_items_in_order(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return httpx.Response(200, json=[3, 1, 2])
        item_id = request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
        return httpx.Response(
            200,
            json={"id": int(item_id), "title": f"Story {item_id}", "type": "story"},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = HackerNewsAdapter(http)
    result = await adapter.execute(
        "feed.list",
        FeedOptions(feed="top", limit=2),
        request_id="test",
    )
    await http.close()

    items = result.data["items"]
    assert [item["id"] for item in items] == [3, 1]
    assert result.source_urls == [
        "https://hacker-news.firebaseio.com/v0/topstories.json",
        "https://hacker-news.firebaseio.com/v0/item/3.json",
        "https://hacker-news.firebaseio.com/v0/item/1.json",
    ]
    assert result.page is not None
    assert result.page.total == 2


async def test_removed_stories_do_not_supply_citations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("stories.json"):
            return httpx.Response(200, json=[37, 38, 39])
        if request.url.path.endswith("/37.json"):
            return httpx.Response(404)
        if request.url.path.endswith("/38.json"):
            return httpx.Response(200, content=b"null")
        return httpx.Response(200, json={"id": 39, "title": "Available"})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await HackerNewsAdapter(http).execute(
            "feed.list", FeedOptions(), request_id="test"
        )
    finally:
        await http.close()
    assert [item["id"] for item in result.data["items"]] == [39]
    assert result.source_urls == [
        "https://hacker-news.firebaseio.com/v0/topstories.json",
        "https://hacker-news.firebaseio.com/v0/item/39.json",
    ]


async def test_search_uses_algolia_filters(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "hn.algolia.com"
        assert request.url.params["query"] == "zig"
        assert request.url.params["numericFilters"] == "points>=100"
        return httpx.Response(
            200,
            json={
                "hits": [{"objectID": "1", "title": "Zig"}],
                "nbHits": 1,
                "nbPages": 1,
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = HackerNewsAdapter(http)
    result = await adapter.execute(
        "search",
        SearchOptions(query="zig", min_points=100),
        request_id="test",
    )
    await http.close()

    assert result.data["count"] == 1
    assert result.data["hits"][0]["title"] == "Zig"


async def test_a_feed_whose_items_cannot_be_read_is_not_an_empty_feed(settings) -> None:
    async def read(listed: list[object]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v0/topstories.json":
                return httpx.Response(200, json=listed)
            return httpx.Response(200, content=b"null")

        http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
        try:
            return await HackerNewsAdapter(http).execute(
                "feed.list", FeedOptions(feed="top", limit=2), request_id="test"
            )
        finally:
            await http.close()

    for listed in ([{"id": 1}], [1, 2]):
        with pytest.raises(UpstreamError, match="not evidence"):
            await read(listed)
    assert (await read([])).data["items"] == []


async def test_a_record_without_its_id_is_an_error_and_null_is_not_found(settings) -> None:
    async def ask(capability, options, body):
        http = HttpGateway(
            settings,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body)),
            resolve_dns=False,
        )
        try:
            return await call_adapter(HackerNewsAdapter(http), capability, options)
        finally:
            await http.close()

    for call in (("items.get", {"id": 1}), ("users.get", {"username": "example"})):
        for body in ("{}", '{"status": "ok"}', "[]"):
            with pytest.raises(UpstreamError):
                await ask(*call, body)
        with pytest.raises(ResourceNotFound):
            await ask(*call, "null")
    found = await ask("items.get", {"id": 1}, '{"id": 1, "type": "story"}')
    assert found.data["item"]["id"] == 1
