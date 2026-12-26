from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.audience_sources import (
    GdeltSearchOptions,
    LemmySearchOptions,
    LobstersListOptions,
    PageviewsOptions,
    TopArticlesOptions,
    TrendsTagsOptions,
    build_adapters,
)
from pergamon.providers.base import SourceAdapter

PAGEVIEWS = {
    "items": [
        {
            "project": "en.wikipedia",
            "article": "Albert_Einstein",
            "granularity": "daily",
            "timestamp": "2025010100",
            "access": "all-access",
            "agent": "user",
            "views": 11048,
        },
        {
            "project": "en.wikipedia",
            "article": "Albert_Einstein",
            "granularity": "daily",
            "timestamp": "2025010200",
            "access": "all-access",
            "agent": "user",
            "views": 11614,
        },
    ]
}

TOP_PAGEVIEWS = {
    "items": [
        {
            "project": "en.wikipedia",
            "access": "all-access",
            "year": "2025",
            "month": "01",
            "day": "01",
            "articles": [
                {"article": "Main_Page", "views": 4542992, "rank": 1},
                {"article": "Squid_Game", "views": 540312, "rank": 2},
            ],
        }
    ]
}

GDELT_SEARCH = {
    "articles": [
        {
            "url": "https://example.com/a",
            "title": "Wind power grows",
            "seendate": "20250102T083000Z",
            "domain": "example.com",
            "language": "eng",
            "sourcecountry": "US",
        },
        {
            "url": "https://example.com/a",
            "title": "Duplicate",
            "seendate": "20250102T090000Z",
            "domain": "example.com",
            "language": "eng",
            "sourcecountry": "US",
        },
        {
            "url": "https://example.com/b",
            "title": "Solar boom",
            "seendate": "20250102T073000Z",
            "domain": "example.org",
            "language": "eng",
            "sourcecountry": "DE",
        },
    ]
}

GDELT_VOLUME = {
    "timeline": [
        {
            "series": "Volume Intensity",
            "data": [
                {"date": "20250101T000000Z", "value": 0.5},
                {"date": "20250102T000000Z", "value": 0.75},
            ],
        }
    ]
}

MASTODON_TRENDS = [
    {
        "name": "wrapstodon",
        "url": "https://mastodon.social/tags/wrapstodon",
        "history": [
            {"day": "1735689600", "uses": "120", "accounts": "90"},
            {"day": "1735776000", "uses": "80", "accounts": "60"},
        ],
    },
    {"url": "https://mastodon.social/tags/unnamed", "history": []},
]

LEMMY_SEARCH = {
    "posts": [
        {
            "post": {
                "id": 7,
                "name": "Wayland update",
                "ap_id": "https://lemmy.world/post/7",
                "published": "2025-01-01T10:00:00Z",
                "url": "https://example.com/x",
            },
            "community": {"name": "linux"},
            "counts": {"score": 42, "comments": 7},
        }
    ]
}

LOBSTERS = [
    {
        "short_id": "abc123",
        "created_at": "2025-01-01T12:00:00.000-06:00",
        "title": "A story",
        "url": "https://example.com/story",
        "score": 10,
        "comment_count": 3,
        "tags": ["python"],
        "submitter_user": "alice",
        "short_id_url": "https://lobste.rs/s/abc123",
    }
]

OPENROUTER = {
    "data": [
        {
            "id": "vendor/model-a",
            "name": "Vendor: Model A",
            "context_length": 128000,
            "pricing": {"prompt": "0.000001", "completion": "0.000002"},
        },
        {"id": "vendor/model-b", "name": "Vendor: Model B"},
    ]
}


async def test_pageviews_maps_daily_observations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "wikimedia.org"
        assert request.url.path == (
            "/api/rest_v1/metrics/pageviews/per-article/"
            "en.wikipedia.org/all-access/user/Albert_Einstein/daily/20250101/20250110"
        )
        return httpx.Response(200, json=PAGEVIEWS)

    adapter = _one(settings, handler, "wikimedia-pageviews")
    result = await call_adapter(
        adapter,
        "articles.pageviews",
        {"article": "Albert_Einstein", "start": "20250101", "end": "20250110"},
    )
    assert result.data["count"] == 2 == len(result.primitives)
    assert result.data["days"][0]["views"] == 11048
    first = result.primitives[0]
    assert first.metric == "pageviews" and first.value == 11048
    assert first.observed_at == datetime(2025, 1, 1, tzinfo=UTC)
    assert result.attribution == "Wikimedia Foundation Pageviews API"


async def test_pageviews_days_window_ends_yesterday(settings) -> None:
    start, end = PageviewsOptions(article="X", days=3).window()
    assert len(start) == len(end) == 8
    assert int(end) <= int(datetime.now(tz=UTC).strftime("%Y%m%d")) - 1
    assert int(end) - int(start) == 2


async def test_top_pageviews_maps_ranked_observations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        expected = "/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/2025/01/01"
        assert request.url.path == expected
        return httpx.Response(200, json=TOP_PAGEVIEWS)

    adapter = _one(settings, handler, "wikimedia-pageviews")
    result = await call_adapter(adapter, "articles.top", {"date": "20250101"})
    assert result.data["count"] == 2 == len(result.primitives)
    ranks = [p.dimensions["rank"] for p in result.primitives]
    assert ranks == [1, 2]
    assert result.primitives[0].value == 4542992


async def test_gdelt_search_dedupes_and_maps_publications(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.gdeltproject.org"
        params = request.url.params
        assert params["query"] == "renewable energy"
        assert params["mode"] == "artlist" and params["maxrecords"] == "5"
        assert params["format"] == "json"
        return httpx.Response(200, json=GDELT_SEARCH)

    adapter = _one(settings, handler, "gdelt")
    result = await call_adapter(adapter, "news.search", {"query": "renewable energy", "limit": 5})
    assert result.data["count"] == 2 == len(result.primitives)
    titles = [p.title for p in result.primitives]
    assert titles == ["Wind power grows", "Solar boom"]
    assert result.primitives[0].published_at == datetime(2025, 1, 2, 8, 30, tzinfo=UTC)
    assert result.primitives[0].venue == "example.com"


async def test_gdelt_volume_maps_timeline_observations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["mode"] == "timelinevol"
        assert request.url.params["timespan"] == "2week"
        return httpx.Response(200, json=GDELT_VOLUME)

    adapter = _one(settings, handler, "gdelt")
    result = await call_adapter(
        adapter, "news.volume", {"query": "renewable energy", "timespan": "2week"}
    )
    assert result.data["count"] == 2 == len(result.primitives)
    assert result.primitives[0].metric == "article_volume"
    assert result.primitives[0].value == 0.5
    assert result.primitives[0].observed_at == datetime(2025, 1, 1, tzinfo=UTC)


async def test_mastodon_trends_sum_history(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "mastodon.social"
        assert request.url.path == "/api/v1/trends/tags"
        assert request.url.params["limit"] == "5"
        return httpx.Response(200, json=MASTODON_TRENDS)

    adapter = _one(settings, handler, "mastodon")
    result = await call_adapter(adapter, "trends.tags", {"limit": 5})
    assert result.data["count"] == 1 == len(result.primitives)
    assert result.primitives[0].value == 200
    assert result.primitives[0].dimensions["accounts"] == 150


async def test_lemmy_search_maps_posts(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "lemmy.world"
        assert request.url.path == "/api/v3/search"
        params = request.url.params
        assert params["q"] == "linux" and params["type_"] == "Posts" and params["limit"] == "5"
        return httpx.Response(200, json=LEMMY_SEARCH)

    adapter = _one(settings, handler, "lemmy")
    result = await call_adapter(adapter, "posts.search", {"query": "linux", "limit": 5})
    assert result.data["count"] == 1 == len(result.primitives)
    post = result.primitives[0]
    assert post.title == "Wayland update"
    assert post.url == "https://lemmy.world/post/7"
    assert post.attributes["score"] == 42


async def test_lobsters_maps_stories(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "lobste.rs"
        assert request.url.path == "/hottest.json"
        assert request.url.params["page"] == "2"
        return httpx.Response(200, json=LOBSTERS)

    adapter = _one(settings, handler, "lobsters")
    result = await call_adapter(adapter, "stories.list", {"page": 2})
    assert result.data["count"] == 1 == len(result.primitives)
    story = result.primitives[0]
    assert story.title == "A story"
    assert story.published_at == datetime(2025, 1, 1, 18, 0, tzinfo=UTC)
    assert story.labels == ["python"]


async def test_openrouter_lists_models(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "openrouter.ai"
        assert request.url.path == "/api/v1/models"
        return httpx.Response(200, json=OPENROUTER)

    adapter = _one(settings, handler, "openrouter")
    result = await call_adapter(adapter, "models.list", {})
    assert result.data["count"] == 2 == len(result.primitives)
    first = result.primitives[0]
    assert first.identifiers["openrouter_id"] == "vendor/model-a"
    assert first.attributes["context_length"] == 128000
    assert first.attributes["prompt_price"] == 1e-06


async def test_empty_results_are_honest_zero(settings) -> None:
    empty_cases: list[tuple[Any, str, str, dict[str, Any]]] = [
        ({"articles": []}, "gdelt", "news.search", {"query": "quiet topic"}),
        ([], "mastodon", "trends.tags", {}),
        ({"posts": []}, "lemmy", "posts.search", {"query": "zzz"}),
    ]
    for payload, provider, capability, options in empty_cases:

        def handler(request: httpx.Request, _payload: object = payload) -> httpx.Response:
            return httpx.Response(200, json=_payload)

        adapter = _one(settings, handler, provider)
        result = await call_adapter(adapter, capability, options)
        assert result.data["count"] == 0
        assert result.primitives == []


async def test_non_2xx_raises_upstream_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"httpCode": 404, "httpReason": "Not Found"})

    adapter = _one(settings, handler, "wikimedia-pageviews")
    with pytest.raises(UpstreamError):
        await call_adapter(
            adapter,
            "articles.pageviews",
            {"article": "Missing_Article", "start": "20250101", "end": "20250110"},
        )


async def test_unsupported_capability_raises(settings) -> None:
    adapter = _one(settings, lambda request: httpx.Response(200, json={}), "openrouter")
    with pytest.raises(KeyError):
        await call_adapter(adapter, "posts.search", {})


def test_options_validation_rejects_bad_input() -> None:
    with pytest.raises(ValidationError):
        PageviewsOptions(article="A_B", start="20250101")  # start without end
    with pytest.raises(ValidationError):
        PageviewsOptions(article="has/slash")
    with pytest.raises(ValidationError):
        PageviewsOptions(article="A", days=100)  # window too long
    with pytest.raises(ValidationError):
        TopArticlesOptions(date="2025-01-01")
    with pytest.raises(ValidationError):
        GdeltSearchOptions(query="x")  # too short
    with pytest.raises(ValidationError):
        LemmySearchOptions(query="linux", sort="Hot")
    with pytest.raises(ValidationError):
        LobstersListOptions(page=0)
    with pytest.raises(ValidationError):
        TrendsTagsOptions(limit=99)


def test_build_adapters_registers_each_provider(settings) -> None:
    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise AssertionError("no network during construction")

    gateway = HttpGateway(settings, transport=_Transport(), resolve_dns=False)
    adapters = build_adapters(gateway)
    assert all(isinstance(adapter, SourceAdapter) for adapter in adapters)
    ids = {adapter.provider_id for adapter in adapters}
    assert ids == {
        "wikimedia-pageviews",
        "gdelt",
        "mastodon",
        "lemmy",
        "lobsters",
        "openrouter",
    }


def _one(settings: Any, handler: Any, provider_id: str) -> SourceAdapter:
    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    for adapter in build_adapters(gateway):
        if adapter.provider_id == provider_id:
            return adapter
    raise AssertionError(f"missing adapter {provider_id}")


async def test_distinct_articles_can_share_a_rank(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "articles": [
                            {"article": title, "views": 1400, "rank": 37} for title in ("A", "B")
                        ]
                    }
                ]
            },
        )

    adapter = _one(settings, handler, "wikimedia-pageviews")
    result = await call_adapter(adapter, "articles.top", {"date": "20250101"})
    assert len({p.id for p in result.primitives}) == 2
    assert [p.dimensions["rank"] for p in result.primitives] == [37, 37]


SAMPLE_DAYS = {"article": "Sample", "start": "20250101", "end": "20250110"}


@pytest.mark.parametrize(
    ("provider", "capability", "options", "body"),
    [
        ("wikimedia-pageviews", "articles.pageviews", SAMPLE_DAYS, {"items": [{"count": 1}]}),
        (
            "wikimedia-pageviews",
            "articles.top",
            {"date": "20250101"},
            {"items": [{"articles": [{"title": "Sample"}]}]},
        ),
        ("gdelt", "news.search", {"query": "topic"}, {"articles": [{"link": "https://a.example"}]}),
        ("gdelt", "news.search", {"query": "topic"}, {"status": "busy"}),
        ("gdelt", "news.volume", {"query": "topic"}, {"timeline": [{"points": []}]}),
        ("gdelt", "news.volume", {"query": "topic"}, {"timeline": [{"data": [{"day": "1"}]}]}),
        ("mastodon", "trends.tags", {}, [{"name": "sample"}]),
        ("lemmy", "posts.search", {"query": "zzz"}, {"posts": [{"item": {"id": 1}}]}),
        ("lobsters", "stories.list", {}, [{"headline": "Sample"}]),
        ("openrouter", "models.list", {}, {"data": [{"slug": "sample"}]}),
    ],
)
async def test_a_changed_answer_is_not_an_empty_answer(
    settings, provider, capability, options, body
) -> None:
    adapter = _one(settings, lambda request: httpx.Response(200, json=body), provider)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, capability, options)


@pytest.mark.parametrize(
    ("provider", "capability", "options", "body"),
    [
        ("wikimedia-pageviews", "articles.pageviews", SAMPLE_DAYS, {"items": []}),
        ("gdelt", "news.search", {"query": "topic"}, {}),
        ("gdelt", "news.volume", {"query": "topic"}, {"timeline": []}),
        ("lobsters", "stories.list", {}, []),
        ("openrouter", "models.list", {}, {"data": []}),
    ],
)
async def test_an_empty_answer_stays_empty(settings, provider, capability, options, body) -> None:
    adapter = _one(settings, lambda request: httpx.Response(200, json=body), provider)
    assert (await call_adapter(adapter, capability, options)).data["count"] == 0


async def test_a_partly_unreadable_list_says_how_many_rows_are_left_out(settings) -> None:
    body = [{"short_id": "a1", "title": "Sample"}, {"headline": "Other"}]
    adapter = _one(settings, lambda request: httpx.Response(200, json=body), "lobsters")
    result = await call_adapter(adapter, "stories.list", {})
    assert result.data["count"] == 1
    assert "1 of 2 rows" in result.data["note"]
