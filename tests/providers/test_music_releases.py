"""MusicBrainz release editions: releases.search and releases.get.

Fixtures are trimmed from public musicbrainz.org responses observed 2026-12-13
(OK Computer US/AR editions, Watch the Throne US edition). Variants marked "synthetic"
change one field of a real shape to exercise a case the sample did not contain.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.entertainment_sources import MusicBrainzAdapter

ARTIST = {
    "id": "a74b1b7f-71a5-4011-9441-d0b5e4122711",
    "name": "Radiohead",
    "sort-name": "Radiohead",
}
US_RELEASE = "6a09041b-0f79-3278-88d9-0552dd28d37f"
AR_RELEASE = "3c8cbdc8-555f-3987-8f03-6baf9488d1b0"
GROUP = "b1392450-e666-3926-a536-22c65f834433"
THRONE = "e08a3b6c-22ff-423a-8706-adbd45203698"

SEARCH_US = {
    "id": US_RELEASE,
    "score": 100,
    "title": "OK Computer",
    "status": "Official",
    "packaging": "Jewel Case",
    "text-representation": {"language": "eng", "script": "Latn"},
    "artist-credit": [{"name": "Radiohead", "artist": ARTIST}],
    "release-group": {"id": GROUP, "title": "OK Computer", "primary-type": "Album"},
    "date": "1997-07-01",
    "country": "US",
    "release-events": [
        {
            "date": "1997-07-01",
            "area": {"name": "United States", "iso-3166-1-codes": ["US"]},
        }
    ],
    "barcode": "724385522925",
    "asin": "B000002UJQ",
    "label-info": [
        {
            "catalog-number": "CDP 7243 8 55229 2 5",
            "label": {"id": "abea2d3e-eabf-4480-ab24-9382dd642c73", "name": "Capitol Records"},
        }
    ],
    "track-count": 12,
    "media": [{"format": "CD", "disc-count": 16, "track-count": 12}],
}
SEARCH_AR = {
    **SEARCH_US,
    "id": AR_RELEASE,
    "date": "1997",
    "country": "AR",
    "release-events": [{"date": "1997", "area": {"name": "Argentina", "iso-3166-1-codes": ["AR"]}}],
    "barcode": "724385522925",
    "label-info": [],
}
# synthetic: no date, no country, no events, no barcode (title-only edition)
SEARCH_BARE = {
    "id": "11111111-2222-4333-8444-555555555555",
    "score": 77,
    "title": "OK Computer",
    "artist-credit": [{"name": "Radiohead", "artist": ARTIST}],
    "track-count": 12,
}
SEARCH_BODY = {
    "created": "2026-12-13T23:22:58.111Z",
    "count": 39,
    "offset": 0,
    "releases": [SEARCH_US, SEARCH_AR, SEARCH_BARE, SEARCH_US],
}

JAY = {"id": "f82bcf78-5b69-4622-a5ef-73800768d9ac", "name": "JAŸ-Z", "sort-name": "Jay-Z"}
YE = {"id": "164f0d73-1234-4e2c-8743-d77bf2191051", "name": "Ye", "sort-name": "Ye"}
THRONE_CREDIT = [
    {"name": "JAY Z", "artist": JAY, "joinphrase": " & "},
    {"name": "Kanye West", "artist": YE, "joinphrase": ""},
]


def _track(position: int, title: str, length: int | None, rec_length: int | None, **extra: Any):
    return {
        "id": f"00000000-0000-4000-8000-{position:012d}",
        "position": position,
        "number": str(position),
        "title": title,
        "length": length,
        "recording": {
            "id": f"99999999-0000-4000-8000-{position:012d}",
            "title": title,
            "length": rec_length,
            "isrcs": ["USUM71111617"] if position == 1 else [],
        },
        **extra,
    }


# Tracks 1-3 carry the observed lengths; the track length and the recording length differ
# on track 2 exactly as MusicBrainz returned them.
LOOKUP = {
    "id": THRONE,
    "title": "Watch the Throne",
    "status": "Official",
    "date": "2011-08-12",
    "country": "US",
    "barcode": "602527650579",
    "disambiguation": "",
    "artist-credit": THRONE_CREDIT,
    "release-group": {
        "id": "a96597aa-93b4-4e14-9e6e-03892ab24979",
        "title": "Watch the Throne",
        "primary-type": "Album",
        "secondary-types": [],
        "first-release-date": "2011-08-08",
    },
    "release-events": [
        {"date": "2011-08-12", "area": {"name": "United States", "iso-3166-1-codes": ["US"]}}
    ],
    "label-info": [
        {
            "catalog-number": "B0015426-02",
            "label": {"id": "4cccc72a-0bd0-433a-905e-dad87871397d", "name": "Roc-A-Fella Records"},
        }
    ],
    "media": [
        {
            "position": 1,
            "format": "CD",
            "title": "",
            "track-count": 3,
            "tracks": [
                _track(1, "No Church in the Wild", 272506, 272506),
                _track(2, "Lift Off", 266253, 266248),
                _track(3, "Niggas in Paris", 219333, 219000),
            ],
        }
    ],
}


def _gateway(settings: Any, handler: Any) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def _respond(payload: Any, seen: list[httpx.Request] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=payload)

    return handler


async def _search(settings: Any, options: dict[str, Any], payload: Any = SEARCH_BODY):
    seen: list[httpx.Request] = []
    http = _gateway(settings, _respond(payload, seen))
    result = await call_adapter(MusicBrainzAdapter(http), "releases.search", options)
    await http.close()
    return result, seen


async def _get(settings: Any, payload: Any, mbid: str = THRONE):
    seen: list[httpx.Request] = []
    http = _gateway(settings, _respond(payload, seen))
    result = await call_adapter(MusicBrainzAdapter(http), "releases.get", {"mbid": mbid})
    await http.close()
    return result, seen


def test_descriptor_keeps_artist_search_and_adds_release_operations(settings) -> None:
    adapter = MusicBrainzAdapter(_gateway(settings, _respond({})))
    assert [c.id for c in adapter.descriptor.capabilities] == [
        "artists.search",
        "releases.search",
        "releases.get",
    ]
    assert adapter.primitive_capabilities() == {"artists.search", "releases.search", "releases.get"}


async def test_artist_search_is_unchanged(settings) -> None:
    body = {"artists": [{"id": ARTIST["id"], "name": "Radiohead", "score": 100, "country": "GB"}]}
    http = _gateway(settings, _respond(body))
    result = await call_adapter(MusicBrainzAdapter(http), "artists.search", {"query": "radiohead"})
    await http.close()

    assert result.data["artists"][0]["mbid"] == ARTIST["id"]
    assert result.primitives[0].id == f"musicbrainz:artist/{ARTIST['id']}"
    assert result.primitives[0].entity_type == "artist"  # type: ignore[union-attr]


async def test_search_request_uses_phrase_query_and_country(settings) -> None:
    result, seen = await _search(
        settings, {"artist": "Radiohead", "album": "OK Computer", "country": "us", "limit": 3}
    )

    request = seen[0]
    assert request.url.host == "musicbrainz.org"
    assert request.url.path == "/ws/2/release"
    assert request.url.params["query"] == (
        'artist:"Radiohead" AND release:"OK Computer" AND country:US'
    )
    assert request.url.params["fmt"] == "json"
    assert request.url.params["limit"] == "3"
    assert "pergamon" in request.headers["user-agent"].lower()
    assert result.data["query"] == request.url.params["query"]
    assert result.source_urls[0].startswith("https://musicbrainz.org/ws/2/release?")


async def test_search_without_country_leaves_country_out_and_escapes_quotes(settings) -> None:
    _, seen = await _search(settings, {"artist": 'The "Quoted" \\ Band', "album": "A"})

    assert seen[0].url.params["query"] == 'artist:"The \\"Quoted\\" \\\\ Band" AND release:"A"'
    assert seen[0].url.params["limit"] == "10"


async def test_search_returns_one_row_per_edition_with_dates_at_stated_precision(settings) -> None:
    result, _ = await _search(settings, {"artist": "Radiohead", "album": "OK Computer"})

    rows = result.data["releases"]
    assert [r["mbid"] for r in rows] == [US_RELEASE, AR_RELEASE, SEARCH_BARE["id"]]
    assert result.data["count"] == 3 == len(result.primitives)
    assert result.data["total_matches"] == 39
    assert result.data["truncated"] is True

    us, ar, bare = rows
    assert us["date"] == "1997-07-01" and us["date_precision"] == "day"
    assert us["country"] == "US" and us["status"] == "Official"
    assert us["artist_credit"] == "Radiohead"
    assert us["artists"][0] == {
        "mbid": ARTIST["id"],
        "name": "Radiohead",
        "credited_as": "Radiohead",
        "join_phrase": None,
    }
    assert us["barcode"] == "724385522925"
    assert us["labels"] == [
        {
            "name": "Capitol Records",
            "mbid": "abea2d3e-eabf-4480-ab24-9382dd642c73",
            "catalog_number": "CDP 7243 8 55229 2 5",
        }
    ]
    assert us["formats"] == ["CD"] and us["track_count"] == 12
    assert us["release_group"]["mbid"] == GROUP and us["release_group"]["primary_type"] == "Album"
    assert us["release_events"] == [
        {
            "date": "1997-07-01",
            "date_precision": "day",
            "country_code": "US",
            "area": "United States",
        }
    ]
    assert us["url"] == f"https://musicbrainz.org/release/{US_RELEASE}"
    assert us["score"] == 100

    # A year-only date is returned as the year, never padded to a day.
    assert ar["date"] == "1997" and ar["date_precision"] == "year"
    assert ar["release_events"][0]["date"] == "1997"

    # A title-only edition keeps its gaps as nulls and is not given a date or country.
    assert bare["date"] is None and bare["date_precision"] is None
    assert bare["country"] is None and bare["release_events"] == []
    assert bare["barcode"] is None and bare["labels"] == [] and bare["formats"] == []


async def test_search_primitives_identify_each_edition(settings) -> None:
    result, _ = await _search(settings, {"artist": "Radiohead", "album": "OK Computer"})

    first = result.primitives[0]
    assert first.id == f"musicbrainz:release/{US_RELEASE}"
    assert first.kind == "entity" and first.entity_type == "release"  # type: ignore[union-attr]
    assert first.identifiers == {
        "mbid": US_RELEASE,
        "barcode": "724385522925",
        "release_group_mbid": GROUP,
    }
    assert first.labels == ["Official", "Album"]
    assert first.published_at is None  # dates stay in attributes, at their own precision
    assert len({p.id for p in result.primitives}) == len(result.primitives)


async def test_search_joins_artist_credit_with_join_phrases(settings) -> None:
    row = {**SEARCH_US, "id": THRONE, "title": "Watch the Throne", "artist-credit": THRONE_CREDIT}
    result, _ = await _search(
        settings,
        {"artist": "Jay-Z", "album": "Watch the Throne"},
        {"count": 1, "releases": [row]},
    )

    record = result.data["releases"][0]
    assert record["artist_credit"] == "JAY Z & Kanye West"
    assert record["artists"][0]["name"] == "JAŸ-Z"
    assert record["artists"][0]["credited_as"] == "JAY Z"
    assert record["artists"][0]["join_phrase"] == " & "
    assert result.data["truncated"] is False


async def test_search_empty_result_is_an_empty_list_not_an_error(settings) -> None:
    result, _ = await _search(
        settings, {"artist": "Nobody", "album": "Nothing"}, {"count": 0, "releases": []}
    )

    assert result.data["releases"] == [] and result.data["count"] == 0
    assert result.primitives == []


@pytest.mark.parametrize(
    "options",
    [
        {"artist": "", "album": "x"},
        {"artist": "x", "album": "   "},
        {"artist": "x"},
        {"artist": "x", "album": "y", "country": "USA"},
        {"artist": "x", "album": "y", "country": "1U"},
        {"artist": "x", "album": "y", "limit": 0},
        {"artist": "x", "album": "y", "limit": 26},
        {"artist": "x", "album": "y", "offset": 5},
    ],
)
async def test_search_rejects_invalid_options(settings, options) -> None:
    adapter = MusicBrainzAdapter(_gateway(settings, _respond({})))
    with pytest.raises(ValidationError):
        adapter.capability("releases.search").input_model.model_validate(options)


async def test_search_upstream_error_is_raised(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(500))
    with pytest.raises(UpstreamError, match="HTTP 500"):
        await call_adapter(
            MusicBrainzAdapter(http), "releases.search", {"artist": "a", "album": "b"}
        )
    await http.close()


async def test_get_requests_exact_mbid_with_recordings_and_isrcs(settings) -> None:
    result, seen = await _get(settings, LOOKUP, mbid=THRONE.upper())

    request = seen[0]
    assert request.url.host == "musicbrainz.org"
    assert request.url.path == f"/ws/2/release/{THRONE}"
    assert request.url.params["inc"] == "artist-credits+recordings+labels+isrcs+release-groups"
    assert request.url.params["fmt"] == "json"
    assert result.source_urls == [str(request.url)]


async def test_get_returns_one_self_contained_record_per_track(settings) -> None:
    result, _ = await _get(settings, LOOKUP)

    tracks = result.data["tracks"]
    assert result.data["count"] == 3 == len(tracks) == len(result.primitives)
    first = tracks[0]
    assert first["title"] == "No Church in the Wild"
    assert first["release_mbid"] == THRONE
    assert first["release_title"] == "Watch the Throne"
    assert first["release_artist_credit"] == "JAY Z & Kanye West"
    assert first["release_date"] == "2011-08-12" and first["release_date_precision"] == "day"
    assert first["release_country"] == "US" and first["release_barcode"] == "602527650579"
    assert first["release_group_mbid"] == "a96597aa-93b4-4e14-9e6e-03892ab24979"
    assert first["disc_position"] == 1 and first["disc_format"] == "CD"
    assert first["track_position"] == 1 and first["track_number"] == "1"
    assert first["track_index"] == 1
    assert first["track_mbid"] == "00000000-0000-4000-8000-000000000001"
    assert first["recording_mbid"] == "99999999-0000-4000-8000-000000000001"
    assert first["isrcs"] == ["USUM71111617"]
    assert first["duration_ms"] == 272506 and first["duration_status"] == "track_length"
    # Every track repeats the same release identifiers.
    assert {t["release_mbid"] for t in tracks} == {THRONE}
    assert {t["release_date"] for t in tracks} == {"2011-08-12"}


async def test_get_keeps_track_and_recording_lengths_separate(settings) -> None:
    result, _ = await _get(settings, LOOKUP)

    lift_off = result.data["tracks"][1]
    assert lift_off["duration_ms"] == 266253
    assert lift_off["recording_duration_ms"] == 266248


async def test_get_release_summary_labels_edition_date_apart_from_original_date(settings) -> None:
    result, _ = await _get(settings, LOOKUP)

    release = result.data["release"]
    assert release["date"] == "2011-08-12" and release["country"] == "US"
    assert release["release_group"]["first_release_date"] == "2011-08-08"
    assert release["release_group"]["first_release_date_precision"] == "day"
    assert release["labels"][0]["catalog_number"] == "B0015426-02"
    assert release["track_count"] == 3 == release["tracks_listed"]
    assert release["tracks_complete"] is True
    assert release["total_duration_ms"] == 272506 + 266253 + 219333
    assert release["media"] == [
        {"position": 1, "format": "CD", "title": None, "track_count": 3, "tracks_listed": 3}
    ]
    assert "requested_mbid" not in release


async def test_get_primitives_are_one_track_each(settings) -> None:
    result, _ = await _get(settings, LOOKUP)

    first = result.primitives[0]
    assert first.id == (f"musicbrainz:release/{THRONE}/track/00000000-0000-4000-8000-000000000001")
    assert first.title == "No Church in the Wild"
    assert first.entity_type == "track"  # type: ignore[union-attr]
    assert first.url == "https://musicbrainz.org/recording/99999999-0000-4000-8000-000000000001"
    assert first.identifiers["release_mbid"] == THRONE
    assert first.attributes["duration_ms"] == 272506
    assert len({p.id for p in result.primitives}) == 3


async def test_get_distinguishes_missing_durations_from_known_ones(settings) -> None:
    # synthetic: track 2 has a recording length only, track 3 has neither, track 1 is whole
    media = [
        {
            "position": 1,
            "format": "Vinyl",
            "track-count": 3,
            "tracks": [
                _track(1, "One", 100000, 100000),
                _track(2, "Two", None, 200000),
                _track(3, "Three", None, None),
            ],
        }
    ]
    result, _ = await _get(settings, {**LOOKUP, "media": media})

    one, two, three = result.data["tracks"]
    assert (one["duration_ms"], one["duration_status"]) == (100000, "track_length")
    assert (two["duration_ms"], two["recording_duration_ms"]) == (None, 200000)
    assert two["duration_status"] == "recording_length_only"
    assert (three["duration_ms"], three["recording_duration_ms"]) == (None, None)
    assert three["duration_status"] == "missing"
    release = result.data["release"]
    assert release["tracks_without_track_duration"] == 2
    assert release["total_duration_ms"] is None  # a partial sum would read as a real length


async def test_get_handles_multi_disc_and_non_numeric_track_numbers(settings) -> None:
    # synthetic: two discs, vinyl-style track numbers, a zero-length-free missing "length" key
    disc_one = {
        "position": 1,
        "format": '12" Vinyl',
        "title": "Side A",
        "track-count": 1,
        "tracks": [{**_track(1, "Opener", 60000, 60000), "number": "A1"}],
    }
    track = _track(1, "Closer", 70000, 70000)
    del track["length"]
    disc_two = {"position": 2, "format": '12" Vinyl', "track-count": 1, "tracks": [track]}
    result, _ = await _get(settings, {**LOOKUP, "media": [disc_one, disc_two]})

    opener, closer = result.data["tracks"]
    assert (opener["disc_position"], opener["track_position"], opener["track_number"]) == (
        1,
        1,
        "A1",
    )
    assert opener["disc_title"] == "Side A"
    assert (closer["disc_position"], closer["track_position"]) == (2, 1)
    assert (opener["track_index"], closer["track_index"]) == (1, 2)
    assert closer["duration_status"] == "recording_length_only"
    assert result.data["release"]["track_count"] == 2
    assert [m["position"] for m in result.data["release"]["media"]] == [1, 2]


async def test_get_flags_an_incomplete_track_list(settings) -> None:
    media = [{"position": 1, "format": "CD", "track-count": 5, "tracks": [_track(1, "One", 1, 1)]}]
    result, _ = await _get(settings, {**LOOKUP, "media": media})

    release = result.data["release"]
    assert release["track_count"] == 5 and release["tracks_listed"] == 1
    assert release["tracks_complete"] is False
    assert release["total_duration_ms"] is None


async def test_get_does_not_invent_a_date_or_country(settings) -> None:
    # synthetic: an edition with no date, no country, no events (title-only payload)
    bare = {"id": THRONE, "title": "Watch the Throne", "media": []}
    result, _ = await _get(settings, bare)

    release = result.data["release"]
    assert release["date"] is None and release["date_precision"] is None
    assert release["country"] is None and release["release_events"] == []
    assert result.data["tracks"] == [] and release["tracks_listed"] == 0
    assert not release["tracks_complete"] and release["total_duration_ms"] is None
    assert result.data["count"] == len(result.primitives) == 1
    # An edition with no listed tracks is still returned, as its release record.
    assert result.primitives[0].id == f"musicbrainz:release/{THRONE}"


async def test_get_keeps_partial_dates_and_multiple_release_events(settings) -> None:
    payload = {
        **LOOKUP,
        "date": "1997-06",
        "release-events": [
            {"date": "1997-06", "area": {"name": "Europe", "iso-3166-1-codes": ["XE"]}},
            {"date": "1997", "area": {"name": "[Worldwide]", "iso-3166-1-codes": ["XW"]}},
        ],
    }
    result, _ = await _get(settings, payload)

    release = result.data["release"]
    assert (release["date"], release["date_precision"]) == ("1997-06", "month")
    assert [e["date_precision"] for e in release["release_events"]] == ["month", "year"]
    assert result.data["tracks"][0]["release_date_precision"] == "month"


async def test_get_marks_a_redirected_mbid_instead_of_hiding_it(settings) -> None:
    requested = "22222222-3333-4444-8555-666666666666"
    result, _ = await _get(settings, LOOKUP, mbid=requested)

    assert result.data["release"]["mbid"] == THRONE
    assert result.data["release"]["requested_mbid"] == requested


async def test_get_missing_release_is_not_found(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(404, json={"error": "Not Found"}))
    with pytest.raises(ResourceNotFound, match="No MusicBrainz release"):
        await call_adapter(
            MusicBrainzAdapter(http),
            "releases.get",
            {"mbid": "00000000-0000-4000-8000-000000000000"},
        )
    await http.close()


async def test_get_upstream_error_is_not_reported_as_missing(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(500))
    with pytest.raises(UpstreamError, match="HTTP 500"):
        await call_adapter(MusicBrainzAdapter(http), "releases.get", {"mbid": THRONE})
    await http.close()


async def test_get_rejects_a_release_without_an_id_or_title(settings) -> None:
    http = _gateway(settings, _respond({"media": []}))
    with pytest.raises(UpstreamError, match="no id or title"):
        await call_adapter(MusicBrainzAdapter(http), "releases.get", {"mbid": THRONE})
    await http.close()


@pytest.mark.parametrize(
    "options",
    [
        {"mbid": "not-a-uuid"},
        {"mbid": "6a09041b-0f79-3278-88d9-0552dd28d37"},
        {"mbid": "ZZ09041b-0f79-3278-88d9-0552dd28d37f"},
        {"mbid": THRONE, "extra": 1},
        {},
    ],
)
async def test_get_rejects_invalid_options(settings, options) -> None:
    adapter = MusicBrainzAdapter(_gateway(settings, _respond({})))
    with pytest.raises(ValidationError):
        adapter.capability("releases.get").input_model.model_validate(options)
