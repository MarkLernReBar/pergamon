"""App Store software and podcast episode lookups on the iTunes provider."""

from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import JsonValue, ValidationError

from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.entertainment_sources import ItunesAdapter

APP = {
    "kind": "software",
    "trackId": 570060128,
    "trackName": "Duolingo: Language & Chess",
    "bundleId": "com.duolingo.DuolingoMobile",
    "artistId": 570060151,
    "artistName": "Duolingo",
    "sellerName": "Duolingo, Inc",
    "sellerUrl": "https://www.duolingo.com",
    "averageUserRating": 4.69488,
    "userRatingCount": 1019789,
    "averageUserRatingForCurrentVersion": 4.69,
    "userRatingCountForCurrentVersion": 1019000,
    "version": "7.151.1",
    "primaryGenreName": "Education",
    "genres": ["Education", "Social Networking"],
    "price": 0.0,
    "formattedPrice": "Free",
    "currency": "GBP",
    "releaseDate": "2012-11-13T08:00:00Z",
    "minimumOsVersion": "18.0",
    "contentAdvisoryRating": "4+",
    "trackViewUrl": "https://apps.apple.com/gb/app/duolingo-language-chess/id570060128?uo=4",
}
UNRATED_APP = {
    "kind": "mac-software",
    "trackId": 42,
    "trackName": "Tiny Tool",
    "artistName": "Solo Dev",
    "trackViewUrl": "https://apps.apple.com/us/app/tiny-tool/id42?mt=12",
}
SHOW = {
    "wrapperType": "track",
    "kind": "podcast",
    "collectionId": 1200361736,
    "trackId": 1200361736,
    "collectionName": "The Daily",
    "artistName": "The New York Times",
    "collectionViewUrl": "https://podcasts.apple.com/us/podcast/the-daily/id1200361736?uo=4",
    "trackCount": 2810,
}
EPISODE = {
    "wrapperType": "podcastEpisode",
    "kind": "podcast-episode",
    "trackId": 1000807250158,
    "trackName": "2026 Was the Year of …",
    "collectionId": 1200361736,
    "collectionName": "The Daily",
    "episodeGuid": "2d6af0cf-b6d0-4d28-987b-ce043005306d",
    "releaseDate": "2026-12-13T11:00:00Z",
    "trackTimeMillis": 3084000,
    "description": "A year-end episode.",
    "episodeUrl": "https://example.test/audio.mp3",
    "trackViewUrl": "https://podcasts.apple.com/us/podcast/x/id1200361736?i=1000807250158&uo=4",
}


def _gateway(
    settings: Settings, rows: list[dict[str, JsonValue]], seen: list[httpx.Request]
) -> HttpGateway:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"resultCount": len(rows), "results": rows})

    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_apps_search_preserves_ids_publisher_ratings_country_and_url(settings) -> None:
    seen: list[httpx.Request] = []
    http = _gateway(
        settings, [APP, UNRATED_APP, {"kind": "song", "trackId": 1, "trackName": "x"}], seen
    )
    result = await call_adapter(
        ItunesAdapter(http),
        "apps.search",
        {"query": "duolingo", "country": "gb", "platform": "iphone", "limit": 3},
    )
    await http.close()

    params = seen[0].url.params
    assert seen[0].url.path == "/search"
    assert (params["term"], params["media"], params["entity"]) == (
        "duolingo",
        "software",
        "software",
    )
    assert (params["country"], params["limit"]) == ("GB", "3")
    assert result.data["store_country"] == "GB"
    assert result.data["count"] == 2 == len(result.primitives)  # the song row is not software
    app = result.data["apps"][0]
    assert app["id"] == 570060128
    assert app["publisher"] == "Duolingo, Inc" and app["developer"] == "Duolingo"
    assert app["average_rating"] == 4.69488 and app["rating_count"] == 1019789
    assert app["url"] == APP["trackViewUrl"] and app["country"] == "GB"
    assert result.primitives[0].identifiers == {"itunes_id": "570060128", "store_country": "GB"}
    assert result.source_urls[0].startswith("https://itunes.apple.com/search?")


async def test_apps_without_ratings_keep_ratings_empty(settings) -> None:
    http = _gateway(settings, [UNRATED_APP], [])
    result = await call_adapter(ItunesAdapter(http), "apps.search", {"query": "tiny"})
    await http.close()
    app = result.data["apps"][0]
    assert app["average_rating"] is None and app["rating_count"] is None
    assert app["publisher"] == "Solo Dev" and result.data["store_country"] == "US"


@pytest.mark.parametrize(
    ("platform", "entity"),
    [("iphone", "software"), ("ipad", "iPadSoftware"), ("mac", "macSoftware")],
)
async def test_apps_search_platform_selects_entity(settings, platform: str, entity: str) -> None:
    seen: list[httpx.Request] = []
    http = _gateway(settings, [], seen)
    result = await call_adapter(
        ItunesAdapter(http), "apps.search", {"query": "x", "platform": platform}
    )
    await http.close()
    assert seen[0].url.params["entity"] == entity
    assert result.data["apps"] == [] and result.data["count"] == 0


async def test_apps_get_looks_up_numeric_id_in_store_country(settings) -> None:
    seen: list[httpx.Request] = []
    http = _gateway(settings, [APP], seen)
    result = await call_adapter(
        ItunesAdapter(http), "apps.get", {"app_id": 570060128, "country": "gb"}
    )
    await http.close()
    assert seen[0].url.path == "/lookup"
    assert (seen[0].url.params["id"], seen[0].url.params["country"]) == ("570060128", "GB")
    assert result.data["apps"][0]["id"] == 570060128
    assert result.data["store_country"] == "GB" and len(result.primitives) == 1


async def test_apps_get_missing_in_store_is_not_found(settings) -> None:
    http = _gateway(settings, [], [])
    with pytest.raises(ResourceNotFound, match="570060128.*JP"):
        await call_adapter(ItunesAdapter(http), "apps.get", {"app_id": 570060128, "country": "jp"})
    await http.close()


async def test_apps_get_rejects_non_software_id(settings) -> None:
    http = _gateway(settings, [SHOW], [])
    with pytest.raises(ResourceNotFound):
        await call_adapter(ItunesAdapter(http), "apps.get", {"app_id": 1200361736})
    await http.close()


async def test_podcast_episodes_returns_show_and_episodes(settings) -> None:
    seen: list[httpx.Request] = []
    http = _gateway(settings, [SHOW, EPISODE], seen)
    result = await call_adapter(
        ItunesAdapter(http),
        "podcasts.episodes",
        {"podcast_id": 1200361736, "country": "us", "limit": 1},
    )
    await http.close()
    params = seen[0].url.params
    assert (params["id"], params["entity"], params["country"], params["limit"]) == (
        "1200361736",
        "podcastEpisode",
        "US",
        "1",
    )
    assert result.data["podcast"]["name"] == "The Daily"
    assert result.data["podcast"]["episode_count"] == 2810
    episode = result.data["episodes"][0]
    assert episode["id"] == 1000807250158 and episode["podcast_id"] == 1200361736
    assert episode["publisher"] == "The New York Times"
    assert episode["url"] == EPISODE["trackViewUrl"] and episode["country"] == "US"
    assert result.primitives[0].identifiers["store_country"] == "US"


async def test_podcast_unknown_id_is_not_found(settings) -> None:
    http = _gateway(settings, [], [])
    with pytest.raises(ResourceNotFound):
        await call_adapter(ItunesAdapter(http), "podcasts.episodes", {"podcast_id": 7})
    await http.close()


async def test_upstream_error_is_reported(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(UpstreamError, match="HTTP 500"):
        await call_adapter(ItunesAdapter(http), "apps.get", {"app_id": 1})
    await http.close()


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("apps.search", {"query": "x", "country": "usa"}),
        ("apps.search", {"query": "x", "country": "1a"}),
        ("apps.search", {"query": ""}),
        ("apps.get", {"app_id": "abc"}),
        ("apps.get", {"app_id": 0}),
        ("apps.get", {"app_id": 1, "extra": 1}),
        ("podcasts.episodes", {"podcast_id": 1, "limit": 51}),
    ],
)
async def test_invalid_options_are_rejected(
    settings, capability: str, options: dict[str, JsonValue]
) -> None:
    http = _gateway(settings, [], [])
    with pytest.raises(ValidationError):
        await call_adapter(ItunesAdapter(http), capability, options)
    await http.close()


async def test_existing_media_search_is_unchanged(settings) -> None:
    http = _gateway(settings, [{"trackId": 982, "trackName": "One More Time", "kind": "song"}], [])
    adapter = ItunesAdapter(http)
    result = await call_adapter(adapter, "media.search", {"query": "daft punk"})
    await http.close()
    assert [c.id for c in adapter.descriptor.capabilities] == [
        "media.search",
        "apps.search",
        "apps.get",
        "podcasts.episodes",
    ]
    assert result.data["media"][0]["id"] == 982

@pytest.mark.parametrize(
    "operation, options, rows",
    [
        ("apps.get", {"app_id": 42}, [APP]),
        ("podcasts.episodes", {"podcast_id": 42}, [SHOW, EPISODE]),
    ],
)
async def test_store_lookup_requires_the_requested_id(settings, operation, options, rows):
    http = _gateway(settings, rows, [])
    with pytest.raises(ResourceNotFound):
        await call_adapter(ItunesAdapter(http), operation, options)
    await http.close()


@pytest.mark.parametrize("rated", [True, False])
def test_an_app_rating_requires_a_storefront_and_keeps_unrated_unknown(settings, rated):
    from fastapi.testclient import TestClient

    from pergamon.app import create_app

    application = APP if rated else UNRATED_APP
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"resultCount": 1, "results": [application]})

    settings.enable_ask = True
    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    with TestClient(app) as client:
        query = f"What is the App Store rating for app ID {application['trackId']}"
        pending = client.post("/v1/ask", json={"question": query}).raise_for_status().json()
        assert pending["status"] == "clarify" and "country" in pending["guidance"]
        assert not seen
        reply = client.post("/v1/ask", json={"question": query + " in Canada?"})
        result = reply.raise_for_status().json()
    assert len(seen) == 1 and seen[0].url.params["country"] == "CA"
    assert seen[0].url.params["id"] == str(application["trackId"])
    row, = result["rows"]
    if rated:
        assert result["status"] == "complete"
        assert row["fields"]["average_rating"]["value"] == application["averageUserRating"]
    else:
        assert result["status"] == "partial"
        assert "average_rating" in row["gaps"] and "average_rating" not in row["fields"]
