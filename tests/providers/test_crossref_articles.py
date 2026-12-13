from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.crossref import ArticlesSearchOptions, CrossrefAdapter


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


# Shapes copied from a live api.crossref.org/works response (2026-12-13).
ITEMS = [
    {
        "publisher": "Institute of Electrical and Electronics Engineers (IEEE)",
        "DOI": "10.1109/mc.2026.3667999",
        "type": "journal-article",
        "is-referenced-by-count": 0,
        "title": ["Large Language Models: Where Do We Go From Here?"],
        "container-title": ["Computer"],
        "issued": {"date-parts": [[2026, 11]]},
        "URL": "https://doi.org/10.1109/mc.2026.3667999",
    },
    {
        "publisher": "MDPI AG",
        "DOI": "10.3390/data11120319",
        "type": "journal-article",
        "is-referenced-by-count": 7,
        "title": ["System for Describing Large Language Models in Bulgarian"],
        "container-title": ["Data"],
        "issued": {"date-parts": [[2026, 11, 26]]},
        "URL": "https://doi.org/10.3390/data11120319",
    },
    {
        "DOI": "10.1000/no-count",
        "type": "journal-article",
        "title": ["Sparse record"],
        "issued": {"date-parts": [[None]]},
        "published": {"date-parts": [[2026]]},
    },
]


async def test_articles_search_sends_typed_filters_and_maps_rows(settings) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(
            200, json={"status": "ok", "message": {"total-results": 12231, "items": ITEMS}}
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        CrossrefAdapter(http),
        "articles.search",
        {
            "topic": "large language models",
            "from_date": "2026-11-01",
            "until_date": "2026-11",
            "limit": 3,
            "offset": 6,
        },
    )
    await http.close()

    params = seen[0].params
    assert seen[0].path == "/works"
    assert params["query"] == "large language models"
    assert (
        params["filter"] == "type:journal-article,from-pub-date:2026-11-01,until-pub-date:2026-11"
    )
    assert params["rows"] == "3" and params["offset"] == "6"
    assert "is-referenced-by-count" in params["select"]
    assert result.page is not None
    assert result.page.next_cursor == "9" and result.page.total == 12231

    rows = result.data["articles"]
    assert isinstance(rows, list)
    assert rows[0] == {
        "doi": "10.1109/mc.2026.3667999",
        "title": "Large Language Models: Where Do We Go From Here?",
        "journal": "Computer",
        "publisher": "Institute of Electrical and Electronics Engineers (IEEE)",
        "type": "journal-article",
        "url": "https://doi.org/10.1109/mc.2026.3667999",
        "date": "2026-11",
        "year": 2026,
        "date_precision": "month",
        "date_source": "issued",
        "cited_by_count": 0,
    }
    assert isinstance(rows[1], dict) and rows[1]["date_precision"] == "day"
    assert result.data["items"] == ITEMS
    assert "peer reviewed" in str(result.data["caveat"])


async def test_zero_citations_differ_from_absent_and_falls_back_to_published(settings) -> None:
    http = _gateway(
        settings,
        lambda r: httpx.Response(200, json={"message": {"total-results": 3, "items": ITEMS}}),
    )
    result = await call_adapter(CrossrefAdapter(http), "articles.search", {"topic": "llm"})
    await http.close()

    rows = result.data["articles"]
    assert isinstance(rows, list)
    counts = [row["cited_by_count"] for row in rows if isinstance(row, dict)]
    assert counts == [0, 7, None]
    sparse = rows[2]
    assert isinstance(sparse, dict)
    assert (sparse["date"], sparse["date_precision"], sparse["date_source"]) == (
        "2026",
        "year",
        "published",
    )
    assert sparse["journal"] is None and sparse["publisher"] is None
    assert result.page is not None and result.page.next_cursor is None


async def test_articles_search_without_dates_only_filters_type(settings) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json={"message": {"total-results": 0, "items": []}})

    http = _gateway(settings, handler)
    result = await call_adapter(CrossrefAdapter(http), "articles.search", {"topic": "zzzz"})
    await http.close()

    assert seen[0].params["filter"] == "type:journal-article"
    assert result.data["articles"] == [] and result.data["count"] == 0


@pytest.mark.parametrize(
    "options",
    [
        {"topic": "x", "from_date": "2026-13-01"},
        {"topic": "x", "until_date": "2026-02-30"},
        {"topic": "x", "from_date": "26-11"},
        {"topic": "x", "from_date": "0000"},
        {"topic": "x", "from_date": "2026-11-15", "until_date": "2026-11-14"},
        {"topic": "x", "from_date": "2026-12", "until_date": "2026-11"},
        {"topic": "", "from_date": "2026"},
    ],
)
def test_invalid_dates_and_topics_are_rejected_before_any_request(options) -> None:
    with pytest.raises(ValidationError):
        ArticlesSearchOptions.model_validate(options)


def test_same_day_and_overlapping_precision_ranges_are_valid() -> None:
    ArticlesSearchOptions(topic="x", from_date="2026-11-15", until_date="2026-11-15")
    ArticlesSearchOptions(topic="x", from_date="2026-11-30", until_date="2026-11")
    ArticlesSearchOptions(topic="x", from_date="2024", until_date="2024-02-29")


async def test_crossref_validation_failure_is_surfaced_not_empty(settings) -> None:
    body = {
        "status": "failed",
        "message-type": "validation-failure",
        "message": [{"type": "select-not-available", "message": "bad select"}],
    }
    http = _gateway(settings, lambda r: httpx.Response(400, json=body))
    with pytest.raises(UpstreamError):
        await call_adapter(CrossrefAdapter(http), "articles.search", {"topic": "x"})
    await http.close()
