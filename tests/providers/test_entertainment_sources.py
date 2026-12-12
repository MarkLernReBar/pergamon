from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.entertainment_sources import (
    ChessAdapter,
    DeezerAdapter,
    ItunesAdapter,
    JolpicaF1Adapter,
    MlbStatsAdapter,
    MusicBrainzAdapter,
    NhlAdapter,
    OpenLigaAdapter,
    RadioBrowserAdapter,
    TvMazeAdapter,
    build_adapters,
)

TVMAZE_SEARCH = [
    {
        "score": 0.9,
        "show": {
            "id": 139,
            "name": "The Godfather of Birmingham",
            "url": "https://www.tvmaze.com/shows/139/godfather-of-birmingham",
            "premiered": "2013-09-03",
            "status": "Ended",
            "language": "English",
            "genres": ["Drama", "Crime"],
            "network": {"name": "BBC One"},
            "rating": {"average": 8.5},
            "summary": "<p>Birmingham gangsters.</p>",
        },
    }
]

ITUNES_SEARCH = {
    "resultCount": 1,
    "results": [
        {
            "trackId": 982,
            "trackName": "One More Time",
            "artistName": "Daft Punk",
            "collectionName": "Discovery",
            "kind": "song",
            "primaryGenreName": "Electronic",
            "releaseDate": "2001-03-12T08:00:00Z",
            "trackViewUrl": "https://music.apple.com/album/one-more-time/982?i=982",
            "previewUrl": "https://audio-ssl.itunes.apple.com/preview.m4a",
        }
    ],
}

MUSICBRAINZ_SEARCH = {
    "count": 1,
    "artists": [
        {
            "id": "a74b1b7f-71a5-4011-9441-d0b5e4122711",
            "name": "Radiohead",
            "score": 100,
            "type": "Group",
            "country": "GB",
            "disambiguation": "English rock band",
            "area": {"name": "United Kingdom"},
            "tags": [{"name": "rock", "count": 12}],
        }
    ],
}

RADIO_STATIONS = [
    {
        "stationuuid": "960a12cd-1234-4a11-b2b4-e5d1f4b0a7b3",
        "name": "FIP",
        "url": "https://icecast.radiofrance.fr/fip-midfi.mp3",
        "url_resolved": "https://icecast.radiofrance.fr/fip-midfi.mp3",
        "homepage": "https://www.radiofrance.fr/fip",
        "tags": "jazz,culture",
        "country": "France",
        "countrycode": "FR",
        "language": "french",
        "codec": "MP3",
        "bitrate": 192,
        "votes": 900,
    }
]

DEEZER_SEARCH = {
    "total": 1,
    "data": [
        {
            "id": 3135556,
            "title": "Harder, Better, Faster, Stronger",
            "duration": 224,
            "link": "https://www.deezer.com/track/3135556",
            "preview": "https://cdns-preview.deezer.com/preview.mp3",
            "explicit_lyrics": False,
            "rank": 987654,
            "artist": {"id": 27, "name": "Daft Punk"},
            "album": {"id": 302127, "title": "Discovery"},
        }
    ],
}

MLB_TEAMS = {
    "teams": [
        {
            "id": 147,
            "name": "New York Yankees",
            "teamName": "Yankees",
            "franchiseName": "New York",
            "abbreviation": "NYY",
            "locationName": "Bronx, NY",
            "firstYearOfPlay": "1903",
            "league": {"id": 103, "name": "American League"},
            "division": {"id": 201, "name": "American League East"},
            "venue": {"id": 3313, "name": "Yankee Stadium"},
        }
    ]
}

NHL_TEAMS = {
    "data": [
        {
            "id": 10,
            "franchiseId": 18,
            "fullName": "Toronto Maple Leafs",
            "leagueId": 133,
            "rawTricode": "TOR",
            "triCode": "TOR",
        }
    ]
}

OPENLIGA_MATCHES = [
    {
        "matchID": 83269,
        "matchDateTimeUTC": "2026-12-11T19:30:00Z",
        "matchDateTime": "2026-12-11T20:30:00",
        "leagueName": "1. Bundesliga 2026/2027",
        "matchIsFinished": True,
        "group": {"groupName": "13. Spieltag", "groupOrderID": 13},
        "team1": {"teamId": 100, "teamName": "Hamburger SV"},
        "team2": {"teamId": 9, "teamName": "Bayer 04 Leverkusen"},
        "matchResults": [
            {"resultTypeID": 1, "pointsTeam1": 1, "pointsTeam2": 0},
            {"resultTypeID": 2, "pointsTeam1": 2, "pointsTeam2": 1},
        ],
        "location": {"locationStadium": "Volksparkstadion", "locationCity": "Hamburg"},
    }
]

CHESS_PLAYER = {
    "player_id": 41,
    "username": "hikaru",
    "name": "Hikaru Nakamura",
    "title": "GM",
    "country": "https://api.chess.com/pub/country/US",
    "location": "St. Louis, MO",
    "followers": 300000,
    "league": "Legend",
    "status": "premium",
    "joined": 1251667200,
    "last_online": 1760000000,
    "url": "https://api.chess.com/pub/player/hikaru",
}

F1_STANDINGS = {
    "MRData": {
        "total": "1",
        "StandingsTable": {
            "season": "2024",
            "StandingsLists": [
                {
                    "season": "2024",
                    "round": "24",
                    "DriverStandings": [
                        {
                            "position": "1",
                            "positionText": "1",
                            "points": "437",
                            "wins": "9",
                            "Driver": {
                                "driverId": "max_verstappen",
                                "givenName": "Max",
                                "familyName": "Verstappen",
                                "nationality": "Dutch",
                                "dateOfBirth": "1997-09-30",
                                "url": "http://en.wikipedia.org/wiki/Max_Verstappen",
                            },
                            "Constructors": [{"constructorId": "red_bull", "name": "Red Bull"}],
                        }
                    ],
                }
            ],
        },
    }
}


def _gateway(settings: Any, handler: Any) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def _json_ok(payload: Any):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    return handler


async def test_tvmaze_search_maps_shows(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.tvmaze.com"
        assert request.url.params["q"] == "community"
        return httpx.Response(200, json=TVMAZE_SEARCH)

    http = _gateway(settings, handler)
    result = await call_adapter(TvMazeAdapter(http), "shows.search", {"query": "community"})
    await http.close()

    show = result.data["shows"][0]
    assert show["name"] == "The Godfather of Birmingham"
    assert show["network"] == "BBC One"
    assert show["summary"] == "Birmingham gangsters."
    assert result.data["count"] == 1 == len(result.primitives)
    assert result.primitives[0].kind == "entity"
    assert result.primitives[0].id == "tvmaze:show/139"


async def test_itunes_search_maps_media(settings) -> None:
    http = _gateway(settings, _json_ok(ITUNES_SEARCH))
    result = await call_adapter(
        ItunesAdapter(http), "media.search", {"query": "daft punk", "media": "music"}
    )
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    assert result.data["media"][0]["artist"] == "Daft Punk"
    assert result.primitives[0].identifiers == {"itunes_id": "982"}
    assert result.primitives[0].url == "https://music.apple.com/album/one-more-time/982?i=982"


async def test_musicbrainz_search_maps_artists(settings) -> None:
    http = _gateway(settings, _json_ok(MUSICBRAINZ_SEARCH))
    result = await call_adapter(MusicBrainzAdapter(http), "artists.search", {"query": "radiohead"})
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    artist = result.data["artists"][0]
    assert artist["mbid"].startswith("a74b1b7f")
    assert artist["country"] == "GB"
    assert result.primitives[0].id == "musicbrainz:artist/a74b1b7f-71a5-4011-9441-d0b5e4122711"


async def test_radio_browser_search_maps_stations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "de1.api.radio-browser.info"
        assert request.url.params["name"] == "jazz"
        assert request.url.params["order"] == "votes"
        return httpx.Response(200, json=RADIO_STATIONS)

    http = _gateway(settings, handler)
    result = await call_adapter(
        RadioBrowserAdapter(http), "stations.search", {"query": "jazz"}
    )
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    station = result.data["stations"][0]
    assert station["stream_url"].startswith("https://icecast")
    assert station["tags"] == ["jazz", "culture"]


async def test_deezer_search_maps_tracks(settings) -> None:
    http = _gateway(settings, _json_ok(DEEZER_SEARCH))
    result = await call_adapter(DeezerAdapter(http), "tracks.search", {"query": "daft punk"})
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    track = result.data["tracks"][0]
    assert track["artist"] == "Daft Punk"
    assert track["album"] == "Discovery"
    assert result.primitives[0].id == "deezer:track/3135556"


async def test_mlb_teams_search_filters_and_maps(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/teams"
        assert request.url.params["sportId"] == "1"
        assert request.url.params["season"] == "2024"
        return httpx.Response(200, json=MLB_TEAMS)

    http = _gateway(settings, handler)
    result = await call_adapter(
        MlbStatsAdapter(http), "teams.search", {"query": "yankees", "season": 2024}
    )
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    assert result.data["teams"][0]["division"] == "American League East"


async def test_mlb_teams_search_rejects_non_matching_query(settings) -> None:
    http = _gateway(settings, _json_ok(MLB_TEAMS))
    result = await call_adapter(MlbStatsAdapter(http), "teams.search", {"query": "red sox"})
    await http.close()
    assert result.data["count"] == 0 and result.primitives == []


async def test_nhl_teams_search_filters_and_maps(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.nhle.com"
        assert request.url.path == "/stats/rest/en/team"
        return httpx.Response(200, json=NHL_TEAMS)

    http = _gateway(settings, handler)
    result = await call_adapter(NhlAdapter(http), "teams.search", {"query": "maple"})
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    assert result.data["teams"][0]["abbreviation"] == "TOR"
    assert result.primitives[0].id == "nhl:team/10"


async def test_openliga_current_matchday_maps_events(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/getmatchdata/bl1"
        return httpx.Response(200, json=OPENLIGA_MATCHES)

    http = _gateway(settings, handler)
    result = await call_adapter(OpenLigaAdapter(http), "matches.matchday", {"league": "bl1"})
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    match = result.data["matches"][0]
    assert match["score_home"] == 2 and match["score_away"] == 1
    event = result.primitives[0]
    assert event.kind == "event"
    assert event.title == "Hamburger SV vs Bayer 04 Leverkusen"
    assert event.start_at is not None and event.start_at.year == 2026


async def test_openliga_requires_paired_season_and_matchday(settings) -> None:
    http = _gateway(settings, _json_ok([]))
    with pytest.raises(Exception, match="together"):
        await call_adapter(
            OpenLigaAdapter(http), "matches.matchday", {"league": "bl1", "season": 2025}
        )
    await http.close()


async def test_chess_player_maps_person_and_missing_raises(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/pub/player/hikaru"
        return httpx.Response(200, json=CHESS_PLAYER)

    http = _gateway(settings, handler)
    result = await call_adapter(ChessAdapter(http), "players.get", {"username": "hikaru"})
    await http.close()

    assert result.data["profile"][0]["title"] == "GM"
    assert result.data["count"] == 1 == len(result.primitives)
    assert result.primitives[0].kind == "person"
    assert result.primitives[0].name == "Hikaru Nakamura"

    http404 = _gateway(settings, lambda request: httpx.Response(404))
    with pytest.raises(ResourceNotFound):
        await call_adapter(ChessAdapter(http404), "players.get", {"username": "nobody"})
    await http404.close()


async def test_jolpica_f1_standings_map_people(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.jolpi.ca"
        assert "/f1/2024/driverstandings/" in request.url.path
        return httpx.Response(200, json=F1_STANDINGS)

    http = _gateway(settings, handler)
    result = await call_adapter(
        JolpicaF1Adapter(http), "drivers.standings", {"season": "2024", "limit": 5}
    )
    await http.close()

    assert result.data["count"] == 1 == len(result.primitives)
    assert result.data["season"] == "2024"
    driver = result.primitives[0]
    assert driver.kind == "person"
    assert driver.name == "Max Verstappen"
    assert driver.attributes["points"] == 437.0
    assert driver.affiliations == ["Red Bull"]


async def test_unsupported_capability_and_upstream_error(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(500))
    deezer = DeezerAdapter(http)
    options = deezer.capability("tracks.search").input_model.model_validate({"query": "x"})
    with pytest.raises(UpstreamError, match="Unsupported"):
        await deezer.execute("tracks.get", options, request_id="test")
    with pytest.raises(UpstreamError, match="HTTP 500"):
        await call_adapter(DeezerAdapter(http), "tracks.search", {"query": "x"})
    await http.close()


async def test_empty_results_produce_zero_count(settings) -> None:
    http = _gateway(settings, _json_ok({"resultCount": 0, "results": []}))
    result = await call_adapter(ItunesAdapter(http), "media.search", {"query": "nothing"})
    await http.close()
    assert result.data == {"media": [], "count": 0} and result.primitives == []


async def test_options_reject_unknown_fields(settings) -> None:
    http = _gateway(settings, _json_ok({"resultCount": 0, "results": []}))
    with pytest.raises(Exception, match="forbid"):
        await call_adapter(
            TvMazeAdapter(http), "shows.search", {"query": "x", "bogus": True}
        )
    await http.close()


async def test_build_adapters_registers_all_providers(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(500))
    providers = [adapter.provider_id for adapter in build_adapters(http)]
    await http.close()
    assert providers == [
        "tvmaze",
        "itunes",
        "musicbrainz",
        "radio-browser",
        "deezer",
        "mlb-stats",
        "nhl",
        "openliga",
        "chess",
        "jolpica-f1",
    ]
