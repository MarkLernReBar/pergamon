from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.base import SourceAdapter
from pergamon.providers.creator_sources import (
    BlueskyProfileOptions,
    BlueskySearchOptions,
    SteamReviewsOptions,
    build_adapters,
)

ACRYLIC = "did:plc:d4c7w7xvtklwi2mq22xbgny5"
IGDN = "did:plc:xiagb5bxgjoc5ye7mqpbeu32"
TABLETOP = "did:plc:k35yrnrrfxi5wshkgk74clic"

SEARCH = {
    "actors": [
        {
            "did": IGDN,
            "handle": "igdn-official.bsky.social",
            "displayName": "Indie Game Developers Network (IGDN)",
            "description": "A collection of indie game designers who have made board games.",
            "avatar": "https://cdn.bsky.app/img/avatar/plain/x",
        },
        {
            "did": ACRYLIC,
            "handle": "acrylicpixel.bsky.social",
            "displayName": "Indie Game Developer",
            "description": "Indie Game Dev working on 'Little Ghosties'.",
        },
        {
            "did": TABLETOP,
            "handle": "indie-game.example.com",
            "displayName": "Kan",
            "description": "Cooking and travel.",
        },
    ],
    "cursor": "abc",
}

PROFILES = {
    "profiles": [
        {
            "did": IGDN,
            "handle": "igdn-official.bsky.social",
            "displayName": "Indie Game Developers Network (IGDN)",
            "description": "A collection of indie game designers who have made board games.",
            "followersCount": 1210,
            "followsCount": 77,
            "postsCount": 305,
            "createdAt": "2024-12-26T04:44:42.044Z",
            "indexedAt": "2026-08-10T16:20:20.560Z",
            "avatar": "https://cdn.bsky.app/img/avatar/plain/x",
            "viewer": {"muted": False},
        },
        {
            "did": ACRYLIC,
            "handle": "acrylicpixel.bsky.social",
            "displayName": "Indie Game Developer",
            "description": "Indie Game Dev working on 'Little Ghosties'.",
            "followersCount": 679,
            "followsCount": 483,
            "postsCount": 464,
            "createdAt": "2024-10-19T11:14:25.812Z",
            "indexedAt": "2026-12-11T22:17:24.445Z",
        },
        {
            "did": TABLETOP,
            "handle": "indie-game.example.com",
            "displayName": "Kan",
            "description": "Cooking and travel.",
            "followersCount": 528,
            "followsCount": 12,
            "postsCount": 44,
        },
    ]
}

STEAM = {
    "response": {
        "query_summary": {
            "num_reviews": 2,
            "review_score": 9,
            "review_score_desc": "Overwhelmingly Positive",
            "total_positive": 388772,
            "total_negative": 5020,
            "total_reviews": 393792,
        },
        "reviews": [
            {
                "recommendationid": "243732936",
                "author": {"steamid": "76561198000000000", "playtime_forever": 718},
                "language": "russian",
                "review": "Private free text that must never be returned",
                "timestamp_created": 1797177437,
                "timestamp_updated": 1797177500,
                "voted_up": True,
                "votes_up": 3,
                "votes_funny": 1,
                "comment_count": 0,
                "written_during_early_access": False,
            },
            {"recommendationid": "", "timestamp_created": 1797177112},
        ],
        "cursor": "AoJ4ssO0t6IDfvPWoQc=",
        "total_matching": 393792,
    }
}


def _one(settings: Any, handler: Any, provider_id: str) -> SourceAdapter:
    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    for adapter in build_adapters(gateway):
        if adapter.provider_id == provider_id:
            return adapter
    raise AssertionError(f"missing adapter {provider_id}")


async def test_bluesky_search_adds_followers_and_topic_evidence(settings) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        assert request.url.host == "public.api.bsky.app"
        if request.url.path.endswith("searchActors"):
            assert request.url.params["q"] == "indie game developer"
            assert request.url.params["limit"] == "10"
            return httpx.Response(200, json=SEARCH)
        assert request.url.path.endswith("getProfiles")
        assert request.url.params.get_list("actors") == [IGDN, ACRYLIC, TABLETOP]
        return httpx.Response(200, json=PROFILES)

    adapter = _one(settings, handler, "bluesky")
    result = await call_adapter(adapter, "profiles.search", {"query": "indie game developer"})
    assert len(seen) == 2
    assert result.data["count"] == 2
    assert result.data["excluded_without_topic_evidence"] == 1
    assert "not audience size" in str(result.data["notice"])
    first, second = result.primitives
    assert first.kind == "person" and first.id == f"bluesky:{IGDN}"
    assert first.identifiers == {
        "bluesky_did": IGDN,
        "bluesky_handle": "igdn-official.bsky.social",
    }
    assert first.attributes["followers_count"] == 1210
    assert first.attributes["topic_evidence"] == {
        "matched_terms": ["indie", "game", "developer"],
        "matched_in": ["display_name", "description"],
    }
    assert second.published_at == datetime(2024, 10, 19, 11, 14, 25, 812000, tzinfo=UTC)
    assert second.url == f"https://bsky.app/profile/{ACRYLIC}"
    assert "avatar" not in first.attributes and "viewer" not in first.attributes
    assert [u.split("?")[0].rsplit(".", 1)[-1] for u in result.source_urls] == [
        "searchActors",
        "getProfiles",
    ]


async def test_bluesky_search_can_keep_profiles_without_topic_evidence(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("searchActors"):
            return httpx.Response(200, json=SEARCH)
        return httpx.Response(200, json=PROFILES)

    adapter = _one(settings, handler, "bluesky")
    result = await call_adapter(
        adapter,
        "profiles.search",
        {"query": "indie game developer", "require_topic_evidence": False},
    )
    assert result.data["count"] == 3
    unmatched = result.primitives[2]
    assert unmatched.attributes["topic_evidence"] == {"matched_terms": [], "matched_in": []}


async def test_bluesky_search_with_no_actors_makes_one_request(settings) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"actors": []})

    adapter = _one(settings, handler, "bluesky")
    result = await call_adapter(adapter, "profiles.search", {"query": "zzzzqqq nothing"})
    assert result.data["count"] == 0 and result.primitives == []
    assert len(calls) == 1


async def test_bluesky_profile_by_did_returns_counts(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/xrpc/app.bsky.actor.getProfile"
        assert request.url.params["actor"] == ACRYLIC
        return httpx.Response(200, json=PROFILES["profiles"][1])

    adapter = _one(settings, handler, "bluesky")
    result = await call_adapter(adapter, "profiles.get", {"actor": ACRYLIC})
    profile = result.data["profile"]
    assert profile["followers_count"] == 679 and profile["posts_count"] == 464
    assert profile["counts_retrieved_at"]
    assert result.primitives[0].identifiers["bluesky_did"] == ACRYLIC


async def test_bluesky_errors_are_not_hidden(settings) -> None:
    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "InvalidRequest", "message": "Profile not found"})

    with pytest.raises(UpstreamRejected):
        await call_adapter(
            _one(settings, missing, "bluesky"), "profiles.get", {"actor": "nobody.bsky.social"}
        )

    def no_counts(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"did": ACRYLIC, "handle": "a.bsky.social"})

    with pytest.raises(UpstreamError):
        await call_adapter(_one(settings, no_counts, "bluesky"), "profiles.get", {"actor": ACRYLIC})

    def bad_shape(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"profiles": []})

    with pytest.raises(UpstreamError):
        await call_adapter(_one(settings, bad_shape, "bluesky"), "profiles.search", {"query": "ai"})


async def test_steam_reviews_returns_counts_review_text_and_author(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.steampowered.com"
        assert request.url.path == "/IUserReviewsService/GetAppReviews/v1/"
        assert request.url.params["appid"] == "620"
        assert request.url.params["filter"] == "1"
        assert request.url.params["languages[0]"] == "all"
        assert request.url.params["num_per_page"] == "5"
        assert "key" not in request.url.params
        return httpx.Response(200, json=STEAM)

    adapter = _one(settings, handler, "steam-reviews")
    result = await call_adapter(adapter, "reviews.app", {"app_id": 620})
    assert result.data["summary"] == {
        "total_reviews": 393792,
        "total_positive": 388772,
        "total_negative": 5020,
        "review_score": 9,
        "review_score_desc": "Overwhelmingly Positive",
    }
    assert result.data["count"] == 1
    assert "venue" in str(result.data["notice"])
    rec = result.data["reviews"][0]
    assert rec["review"] == "Private free text that must never be returned"
    assert rec["author"] == {"steamid": "76561198000000000", "playtime_forever": 718}
    summary, review = result.primitives
    assert summary.kind == "observation" and summary.value == 393792
    assert summary.identifiers == {"steam_app_id": "620"}
    assert review.kind == "discussion" and review.score == 3
    assert review.summary == "Private free text that must never be returned"
    assert review.author == "76561198000000000"
    assert review.identifiers["steam_review_id"] == "243732936"
    assert review.published_at == datetime.fromtimestamp(1797177437, tz=UTC)
    assert review.attributes["voted_up"] is True


async def test_steam_unknown_app_is_an_honest_empty_result(settings) -> None:
    adapter = _one(
        settings, lambda request: httpx.Response(200, json={"response": {}}), "steam-reviews"
    )
    result = await call_adapter(adapter, "reviews.app", {"app_id": 99999999, "sort": "updated"})
    assert result.data["summary"] is None and result.data["count"] == 0
    assert result.primitives == []


async def test_steam_rejection_and_bad_payload_raise(settings) -> None:
    rejected = _one(settings, lambda request: httpx.Response(403), "steam-reviews")
    with pytest.raises(UpstreamRejected):
        await call_adapter(rejected, "reviews.app", {"app_id": 620})
    bad = _one(settings, lambda request: httpx.Response(200, json=[1]), "steam-reviews")
    with pytest.raises(UpstreamError):
        await call_adapter(bad, "reviews.app", {"app_id": 620})


def test_options_validation_rejects_bad_input() -> None:
    with pytest.raises(ValidationError):
        BlueskySearchOptions(query="x")
    with pytest.raises(ValidationError):
        BlueskySearchOptions(query="indie", limit=26)
    with pytest.raises(ValidationError):
        BlueskyProfileOptions(actor="https://bsky.app/profile/x")
    with pytest.raises(ValidationError):
        BlueskyProfileOptions(actor="not a handle")
    with pytest.raises(ValidationError):
        SteamReviewsOptions(app_id=0)
    with pytest.raises(ValidationError):
        SteamReviewsOptions(app_id=620, limit=21)
    with pytest.raises(ValidationError):
        SteamReviewsOptions(app_id=620, language="en&key=x")
    assert BlueskyProfileOptions(actor="bsky.app").actor == "bsky.app"
    assert BlueskyProfileOptions(actor=ACRYLIC).actor == ACRYLIC


def test_build_adapters_registers_both_providers(settings) -> None:
    class _Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise AssertionError("no network during construction")

    gateway = HttpGateway(settings, transport=_Transport(), resolve_dns=False)
    adapters = build_adapters(gateway)
    assert {adapter.provider_id for adapter in adapters} == {"bluesky", "steam-reviews"}
    for adapter in adapters:
        assert adapter.describe().license and adapter.describe().homepage.startswith("https://")


async def test_bluesky_changed_actors_raise_and_no_actors_stay_empty(settings) -> None:
    def ask(actors, profiles=()):
        def handler(request: httpx.Request) -> httpx.Response:
            if "getProfiles" in request.url.path:
                return httpx.Response(200, json={"profiles": list(profiles)})
            return httpx.Response(200, json={"actors": actors})

        return call_adapter(
            _one(settings, handler, "bluesky"), "profiles.search", {"query": "indie games"}
        )

    with pytest.raises(UpstreamError, match="not evidence"):
        await ask([{"id": "did:plc:a"}])
    with pytest.raises(UpstreamError, match="not evidence"):
        await ask([{"did": "did:plc:a"}], [{"did": "did:plc:a", "name": "a"}])
    assert (await ask([])).data["count"] == 0


async def test_steam_changed_answer_raises_and_zero_reviews_stay_empty(settings) -> None:
    def ask(body):
        adapter = _one(
            settings, lambda request: httpx.Response(200, json={"response": body}), "steam-reviews"
        )
        return call_adapter(adapter, "reviews.app", {"app_id": 620})

    for body in (
        {"summary": {"total": 5}},
        {"query_summary": {"count": 5}, "reviews": []},
        {"reviews": [{"id": "1"}]},
    ):
        with pytest.raises(UpstreamError, match="not evidence"):
            await ask(body)
    zero = {"total_reviews": 0, "total_positive": 0, "total_negative": 0}
    result = await ask({"query_summary": zero, "reviews": []})
    assert result.data["count"] == 0 and result.data["summary"]["total_reviews"] == 0
