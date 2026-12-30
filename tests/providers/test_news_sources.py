from __future__ import annotations

from typing import get_args

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.families import FeedAdapter
from pergamon.providers.news_sources import (
    NEWS_FEED_INDEX,
    NEWS_FEEDS,
    NewsSearchOptions,
    NewsSource,
    PublicNewsAdapter,
)

RSS = (
    b"<rss><channel>"
    b"<item><guid>id-1</guid><title>Enforcement update</title>"
    b"<link>https://www.example.gov/a</link><pubDate>Tue, 02 Dec 2026 10:00:00 +0000</pubDate>"
    b"<description>First release</description><author>Newsroom</author></item>"
    b"<item><guid>id-2</guid><title>Market stability</title>"
    b"<link>https://www.example.gov/b</link><pubDate>Wed, 03 Dec 2026 09:00:00 +0000</pubDate>"
    b"<description>Second release</description></item>"
    b"</channel></rss>"
)

ATOM = (
    b'<feed xmlns="http://www.w3.org/2005/Atom">'
    b"<entry><id>atom-1</id><title>Policy decision</title>"
    b'<link href="https://www.example.bank/a"/><updated>2026-12-04T08:00:00Z</updated>'
    b"<summary>Rates unchanged</summary></entry></feed>"
)


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def adapter_for(settings, handler) -> PublicNewsAdapter:
    http = gateway(settings, handler)
    adapter = PublicNewsAdapter(http)
    return adapter


async def test_news_search_normalizes_rss_items(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://www.justice.gov/news/rss?type=press_release"
        assert request.headers["user-agent"] == settings.user_agent
        return httpx.Response(200, content=RSS)

    adapter = await adapter_for(settings, handler)
    result = await call_adapter(adapter, "news.search", {"source": "justice", "limit": 2})
    await adapter._http.close()

    assert result.data["source"] == "justice"
    assert result.data["publisher"] == "U.S. Department of Justice"
    assert result.data["count"] == 2 == len(result.primitives)
    assert result.data["total_matches"] == 2
    assert result.page is not None and result.page.total == 2
    assert result.source_urls == ["https://www.justice.gov/news/rss?type=press_release"]
    assert result.data["items"][0]["title"] == "Enforcement update"
    assert result.data["items"][0]["url"] == "https://www.example.gov/a"
    assert result.data["items"][0]["published_at"] == "Tue, 02 Dec 2026 10:00:00 +0000"
    first = result.primitives[0]
    assert first.kind == "document"
    assert first.provider == "public-news"
    assert first.id == "public-news:justice:id-1"
    assert first.title == "Enforcement update"
    assert first.url == "https://www.example.gov/a"
    assert first.authors == ["Newsroom"]
    assert first.published_at is not None
    assert first.published_at.year == 2026 and first.published_at.month == 12
    assert first.attributes["source"] == "justice"


async def test_news_search_parses_atom_feeds(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://www.ecb.europa.eu/rss/press.html"
        return httpx.Response(200, content=ATOM)

    adapter = await adapter_for(settings, handler)
    result = await call_adapter(adapter, "news.search", {"source": "ecb"})
    await adapter._http.close()

    assert result.data["count"] == 1
    entry = result.primitives[0]
    assert entry.id == "public-news:ecb:atom-1"
    assert entry.summary == "Rates unchanged"
    assert entry.published_at is not None and entry.published_at.tzinfo is not None


async def test_news_search_query_filters_headlines(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=RSS)

    adapter = await adapter_for(settings, handler)
    result = await call_adapter(
        adapter, "news.search", {"source": "justice", "query": "MARKET", "limit": 10}
    )
    await adapter._http.close()

    assert result.data["count"] == 1
    assert result.data["total_matches"] == 1
    assert result.data["items"][0]["title"] == "Market stability"
    assert result.primitives[0].id == "public-news:justice:id-2"


async def test_news_search_limit_caps_returned_items(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=RSS)

    adapter = await adapter_for(settings, handler)
    result = await call_adapter(adapter, "news.search", {"source": "justice", "limit": 1})
    await adapter._http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    assert result.data["total_matches"] == 2


async def test_news_search_no_query_match_returns_honest_empty(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=RSS)

    adapter = await adapter_for(settings, handler)
    result = await call_adapter(
        adapter, "news.search", {"source": "justice", "query": "nonexistent topic"}
    )
    await adapter._http.close()

    assert result.data["items"] == []
    assert result.data["count"] == 0
    assert result.data["total_matches"] == 0
    assert result.primitives == []
    assert result.page is not None and result.page.total == 0


async def test_news_search_empty_feed_returns_empty(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<rss><channel></channel></rss>")

    adapter = await adapter_for(settings, handler)
    result = await call_adapter(adapter, "news.search", {"source": "sec"})
    await adapter._http.close()

    assert result.data["count"] == 0
    assert result.primitives == []


async def test_news_search_upstream_error_raises(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    adapter = await adapter_for(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "news.search", {"source": "sec"})
    await adapter._http.close()


async def test_news_search_invalid_xml_raises(settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<rss><channel><item>oops")

    adapter = await adapter_for(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "news.search", {"source": "sec"})
    await adapter._http.close()


def test_news_search_options_validation() -> None:
    with pytest.raises(ValidationError):
        NewsSearchOptions.model_validate({"source": "unknown-feed"})
    with pytest.raises(ValidationError):
        NewsSearchOptions.model_validate({"source": "sec", "bogus": True})
    with pytest.raises(ValidationError):
        NewsSearchOptions.model_validate({"source": "sec", "limit": 0})
    with pytest.raises(ValidationError):
        NewsSearchOptions.model_validate({"source": "sec", "limit": 101})
    with pytest.raises(ValidationError):
        NewsSearchOptions.model_validate({"source": "sec", "query": ""})
    with pytest.raises(ValidationError):
        NewsSearchOptions.model_validate({"source": "sec", "query": "x" * 201})
    options = NewsSearchOptions.model_validate({"source": "sec"})
    assert options.limit == 10 and options.query is None


def test_news_literal_matches_registry() -> None:
    assert set(get_args(NewsSource)) == set(NEWS_FEED_INDEX)
    assert len(NEWS_FEEDS) == len(NEWS_FEED_INDEX)
    assert all(feed.url.startswith("https://") for feed in NEWS_FEEDS)
    assert len({feed.url for feed in NEWS_FEEDS}) == len(NEWS_FEEDS)


def test_news_registry_reuses_feed_parser(settings) -> None:
    feed_sites = {feed.alias: feed.url for feed in NEWS_FEEDS}
    adapter_settings = Settings.model_construct(feed_sites=feed_sites)
    parsed = FeedAdapter(adapter_settings, gateway(settings, lambda request: httpx.Response(200)))
    assert sorted(adapter_settings.feed_sites) == sorted(feed_sites)
    assert parsed.configured_options()["feed"] == sorted(feed_sites)


@pytest.mark.parametrize(
    "content",
    [
        b"<html><body>Please sign in</body></html>",
        b"<rss><channel><item><headline>Renamed</headline></item></channel></rss>",
    ],
)
async def test_a_page_that_is_not_the_feed_is_an_error(settings, content) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content)

    adapter = await adapter_for(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "news.search", {"source": "sec"})
    await adapter._http.close()
