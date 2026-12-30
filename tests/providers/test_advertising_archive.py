from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers.advertising_archive import (
    AdViewsAdapter,
    CommercialGetOptions,
    CommercialSearchOptions,
    parse_commercial,
)


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


# Rows below are real AdViews catalog rows (public Internet Archive metadata).
GILLETTE = {
    "identifier": "dmbb14501",
    "title": "Gillette: TRAC II Razor, 1970s (dmbb14501)",
    "description": "Health and Beauty",
}
EASTERN = {
    "identifier": "dmbb01010",
    "title": "Eastern Airlines, 1960s (dmbb01010)",
    "description": "Transportation and Travel",
}
EXACT_YEAR = {
    "identifier": "dmbb28503",
    "title": "P&G: Scope Mouthwash, 1967 (dmbb28503)",
    "description": "Health and Beauty",
}
RANGE = {
    "identifier": "dmbb08334",
    "title": "AMC: 1967 American Motors Car Line, 1966-1967 (dmbb08334)",
    "description": "Automotive",
}
INTERVIEW = {
    "identifier": "advex004",
    "title": "Expert Interview: Jill Katte and Jacqueline Reid, June 2009 (advex004)",
    "description": "AdViews is a digital archive of thousands of vintage television commercials",
}


def search_payload(docs: list[dict[str, str]], total: int | None = None) -> dict[str, object]:
    return {
        "responseHeader": {"status": 0},
        "response": {"numFound": len(docs) if total is None else total, "start": 0, "docs": docs},
    }


async def test_search_builds_phrase_query_and_normalizes_records(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "archive.org"
        assert request.url.path == "/advancedsearch.php"
        assert request.url.params["q"] == (
            'collection:adviews AND mediatype:movies AND title:("Gillette")'
        )
        assert request.url.params["rows"] == "2"
        assert request.url.params["page"] == "1"
        assert request.url.params["output"] == "json"
        assert request.url.params["sort[]"] == "identifier asc"
        return httpx.Response(200, json=search_payload([GILLETTE, EASTERN], total=71))

    http = gateway(settings, handler)
    result = await call_adapter(
        AdViewsAdapter(http), "commercials.search", {"query": "Gillette", "limit": 2}
    )
    await http.close()

    first, second = result.data["commercials"]
    assert first["id"] == "dmbb14501"
    assert first["advertiser"] == "Gillette"
    assert first["product"] == "TRAC II Razor"
    assert first["era_label"] == "1970s"
    assert (first["first_year"], first["last_year"]) == (1970, 1979)
    assert first["date_precision"] == "decade"
    assert first["category"] == "Health and Beauty"
    assert first["medium"] == "television_commercial"
    assert first["creative_url"] == "https://archive.org/details/dmbb14501"
    assert second["advertiser"] == "Eastern Airlines"
    assert second["product"] is None
    assert result.data["count"] == 2
    assert result.data["total_matching_titles"] == 71
    assert result.data["skipped_without_stated_era"] == 0
    assert any("not an air date" in note for note in result.data["notes"])
    assert result.page is not None
    assert result.page.next_cursor == "2"
    assert result.page.total == 71
    assert result.source_urls and "advancedsearch.php" in result.source_urls[0]
    assert [primitive.id for primitive in result.primitives] == [
        "adviews:dmbb14501",
        "adviews:dmbb01010",
    ]
    document = result.primitives[0]
    assert document.url == "https://archive.org/details/dmbb14501"
    assert document.published_at is None
    assert document.attributes["first_year"] == 1970
    assert "date" not in document.attributes


async def test_search_never_exposes_the_archive_upload_date(settings) -> None:
    upload_dated = {**GILLETTE, "date": "2011-03-02T00:00:00Z", "year": 2011}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=search_payload([upload_dated]))

    http = gateway(settings, handler)
    result = await call_adapter(
        AdViewsAdapter(http), "commercials.search", {"query": "Gillette"}
    )
    await http.close()

    record = result.data["commercials"][0]
    assert "2011" not in str(record)
    assert result.primitives[0].published_at is None


async def test_search_category_filter_and_last_page(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["q"].endswith('description:("Automotive")')
        assert request.url.params["page"] == "2"
        return httpx.Response(200, json=search_payload([RANGE], total=21))

    http = gateway(settings, handler)
    result = await call_adapter(
        AdViewsAdapter(http),
        "commercials.search",
        {"query": "AMC", "category": "Automotive", "limit": 20, "page": 2},
    )
    await http.close()

    record = result.data["commercials"][0]
    assert (record["first_year"], record["last_year"]) == (1966, 1967)
    assert record["date_precision"] == "year_range"
    assert record["product"] == "1967 American Motors Car Line"
    assert result.page is not None and result.page.next_cursor is None


async def test_search_skips_rows_without_an_advertiser_and_era_and_says_so(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=search_payload([INTERVIEW, EXACT_YEAR], total=2))

    http = gateway(settings, handler)
    result = await call_adapter(AdViewsAdapter(http), "commercials.search", {"query": "Scope"})
    await http.close()

    assert result.data["count"] == 1
    assert result.data["skipped_without_stated_era"] == 1
    record = result.data["commercials"][0]
    assert record["date_precision"] == "year"
    assert (record["first_year"], record["last_year"]) == (1967, 1967)
    assert record["advertiser"] == "P&G"


async def test_search_empty_result_is_an_honest_empty_page(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=search_payload([], total=0))

    http = gateway(settings, handler)
    result = await call_adapter(AdViewsAdapter(http), "commercials.search", {"query": "Zzyzx"})
    await http.close()

    assert result.data["commercials"] == []
    assert result.data["count"] == 0
    assert result.data["total_matching_titles"] == 0
    assert result.primitives == []
    assert result.page is not None and result.page.next_cursor is None


@pytest.mark.parametrize(
    "options",
    [
        {"query": ""},
        {"query": 'x") OR (collection:movies'},
        {"query": "a\\"},
        {"query": "Gillette", "category": "Weapons"},
        {"query": "Gillette", "limit": 101},
        {"query": "Gillette", "url": "https://example.com"},
    ],
)
def test_search_rejects_unsafe_or_unknown_options(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CommercialSearchOptions.model_validate(options)


@pytest.mark.parametrize(
    "identifier", ["", "adviews", "dmbb1", "../metadata/dmbb01010", "dmbb01010/files", "advex004"]
)
def test_get_rejects_identifiers_outside_adviews(identifier: str) -> None:
    with pytest.raises(ValidationError):
        CommercialGetOptions.model_validate({"identifier": identifier})


async def test_get_reads_one_commercial_record(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/metadata/dmbb01010"
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "identifier": "dmbb01010",
                    "collection": ["adviews_eastern_airlines", "movies", "adviews", "television"],
                    "creator": "Duke University Libraries",
                    "date": "2011-03-02",
                    "description": "Transportation and Travel",
                    "mediatype": "movies",
                    "title": "Eastern Airlines, 1960s (dmbb01010)",
                    "year": "2011",
                },
                "files": [{"name": "dmbb01010.mp4"}],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        AdViewsAdapter(http), "commercials.get", {"identifier": "dmbb01010"}
    )
    await http.close()

    commercial = result.data["commercial"]
    assert commercial["advertiser"] == "Eastern Airlines"
    assert commercial["category"] == "Transportation and Travel"
    assert (commercial["first_year"], commercial["last_year"]) == (1960, 1969)
    assert commercial["creative_url"] == "https://archive.org/details/dmbb01010"
    assert "2011" not in str(commercial)
    assert result.source_urls == ["https://archive.org/metadata/dmbb01010"]
    assert result.primitives[0].id == "adviews:dmbb01010"


async def test_get_missing_identifier_is_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    http = gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(AdViewsAdapter(http), "commercials.get", {"identifier": "dmbb99999"})
    await http.close()


async def test_get_http_404_is_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not found"})

    http = gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(AdViewsAdapter(http), "commercials.get", {"identifier": "dmbb99999"})
    await http.close()


async def test_get_rejects_items_outside_the_adviews_collection(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "identifier": "dmbb01010",
                    "collection": ["opensource_movies"],
                    "mediatype": "movies",
                    "title": "Eastern Airlines, 1960s (dmbb01010)",
                }
            },
        )

    http = gateway(settings, handler)
    with pytest.raises(ResourceNotFound, match="not an AdViews commercial"):
        await call_adapter(AdViewsAdapter(http), "commercials.get", {"identifier": "dmbb01010"})
    await http.close()


async def test_get_rejects_title_without_a_stated_era(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "identifier": "dmbb01010",
                    "collection": ["adviews"],
                    "mediatype": "movies",
                    "title": "Eastern Airlines (dmbb01010)",
                }
            },
        )

    http = gateway(settings, handler)
    with pytest.raises(ResourceNotFound, match="stated era"):
        await call_adapter(AdViewsAdapter(http), "commercials.get", {"identifier": "dmbb01010"})
    await http.close()


async def test_upstream_error_and_rate_limit_are_reported_not_hidden(settings) -> None:
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="maintenance")

    http = gateway(settings, failing)
    with pytest.raises(UpstreamError):
        await call_adapter(AdViewsAdapter(http), "commercials.search", {"query": "Gillette"})
    await http.close()

    def limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "7"}, text="slow down")

    http = gateway(settings, limited)
    with pytest.raises(UpstreamRateLimited):
        await call_adapter(AdViewsAdapter(http), "commercials.search", {"query": "Gillette"})
    await http.close()


async def test_malformed_search_body_is_an_upstream_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"response": {"docs": "none"}})

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(AdViewsAdapter(http), "commercials.search", {"query": "Gillette"})
    await http.close()


@pytest.mark.parametrize(
    ("title", "first", "last", "precision"),
    [
        ("Crest, 1950s-1960s (dmbb00001)", 1950, 1969, "decade_range"),
        ("Chemical Bank, circa 1961 (dmbb07518)", 1961, 1961, "circa_year"),
        ("Studebaker, 1956-1957 (dmbb08820)", 1956, 1957, "year_range"),
        ("Brand: Item, 1966-1970s (dmbb00002)", 1966, 1979, "year_range"),
    ],
)
def test_era_forms(title: str, first: int, last: int, precision: str) -> None:
    record = parse_commercial({"identifier": title.split("(")[1][:-1], "title": title})
    assert record is not None
    assert (record.first_year, record.last_year, record.date_precision) == (first, last, precision)


@pytest.mark.parametrize(
    "doc",
    [
        {"identifier": "dmbb00001", "title": "Brand: Item (dmbb00001)"},
        {"identifier": "dmbb00001", "title": "Brand: Item, 1960s (dmbb00002)"},
        {"identifier": "dmbb00001", "title": "Brand: Item, 2031 (dmbb00001)"},
        {"identifier": "dmbb00001", "title": ", 1960s (dmbb00001)"},
        {"identifier": "advex004", "title": "Brand: Item, 1960s (advex004)"},
        {"identifier": "dmbb00001"},
    ],
)
def test_unparseable_rows_are_dropped_rather_than_guessed(doc: dict[str, str]) -> None:
    assert parse_commercial(doc) is None


async def test_descriptor_declares_scope_license_and_attribution(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(500))
    descriptor = AdViewsAdapter(http).descriptor
    await http.close()
    assert descriptor.id == "adviews"
    assert [capability.id for capability in descriptor.capabilities] == [
        "commercials.search",
        "commercials.get",
    ]
    assert "not air dates" in descriptor.description
    assert "rights vary" in (descriptor.license or "")
    assert "Duke University Libraries" in (descriptor.attribution or "")


async def test_metadata_for_a_different_item_is_not_evidence(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "collection": "adviews",
                    "mediatype": "movies",
                    "identifier": "dmbb01011",
                    "title": "Eastern Airlines, 1960s (dmbb01011)",
                }
            },
        )

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError, match="different commercial"):
        await call_adapter(AdViewsAdapter(http), "commercials.get", {"identifier": "dmbb01010"})
    await http.close()


@pytest.mark.parametrize(
    "payload",
    [
        search_payload([], total=71),
        search_payload([{"id": "dmbb14501", "name": "Gillette: TRAC II Razor, 1970s"}]),
    ],
)
async def test_titles_that_cannot_be_read_are_not_an_empty_result(settings, payload) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(AdViewsAdapter(http), "commercials.search", {"query": "Gillette"})
    await http.close()


async def test_a_page_past_the_end_stays_empty(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json=search_payload([], total=71)))
    result = await call_adapter(
        AdViewsAdapter(http), "commercials.search", {"query": "Gillette", "page": 5}
    )
    await http.close()
    assert result.data["commercials"] == [] and result.data["total_matching_titles"] == 71


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"item": {"title": "Eastern Airlines"}}, UpstreamError),
        ({"metadata": {"identifier": "dmbb01010", "name": "Eastern Airlines"}}, UpstreamError),
        (
            {"metadata": {"identifier": "x", "collection": "adviews", "mediatype": "movies"}},
            UpstreamError,
        ),
        # Another collection's item without a title is readable, and is not a commercial.
        ({"metadata": {"identifier": "dmbb01010", "collection": "texts"}}, ResourceNotFound),
        ({"is_dark": True}, ResourceNotFound),
    ],
)
async def test_a_changed_item_record_is_not_a_missing_item(settings, payload, error) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json=payload))
    with pytest.raises(error):
        await call_adapter(AdViewsAdapter(http), "commercials.get", {"identifier": "dmbb01010"})
    await http.close()
