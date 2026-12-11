from __future__ import annotations

import httpx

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
    assert result.page is not None
    assert result.page.total == 2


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
