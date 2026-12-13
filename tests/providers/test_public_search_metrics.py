from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.public_search_metrics import GovUkSearchAdapter, GovUkSearchOptions

BODY = {
    "total": 4321,
    "start": 10,
    "suggested_queries": ["universal credit sign in"],
    "results": [
        {
            "title": "Sign in to your Universal Credit account",
            "link": "/sign-in-universal-credit",
            "description": "Sign in to your Universal Credit account",
            "format": "transaction",
            "es_score": 32.02,
            "public_timestamp": "2017-08-23T15:17:23Z",
            "organisations": [
                {
                    "title": "Department for Work and Pensions",
                    "slug": "department-for-work-pensions",
                }
            ],
        },
        {"title": "Universal Credit", "link": "/universal-credit", "es_score": 28.5},
    ],
}


async def _run(settings, handler, options):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(GovUkSearchAdapter(http), "pages.rank", options)
    finally:
        await http.close()


async def test_ranks_offset_and_filter_are_sent_and_numbered(settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=BODY)

    result = await _run(
        settings,
        handler,
        {
            "query": "universal credit",
            "start": 10,
            "count": 2,
            "organisation": "department-for-work-pensions",
        },
    )
    params = seen[0].url.params
    assert seen[0].url.host == "www.gov.uk" and seen[0].url.path == "/api/search.json"
    assert params["q"] == "universal credit" and params["start"] == "10"
    assert params["filter_organisations"] == "department-for-work-pensions"
    rows = result.data["records"]
    assert [r["rank"] for r in rows] == [11, 12]
    assert rows[0]["url"] == "https://www.gov.uk/sign-in-universal-credit"
    assert result.primitives[0].attributes["rank"] == 11
    assert rows[0]["organisations"] == ["Department for Work and Pensions"]
    assert result.data["total"] == 4321 and "not demand" in result.data["limitations"]
    assert result.page is not None and result.page.next_cursor == "12" and result.page.total == 4321
    assert result.source_urls[0].startswith("https://www.gov.uk/api/search.json")
    assert result.license and "Open Government Licence" in result.license


async def test_last_page_has_no_cursor(settings) -> None:
    body = {**BODY, "total": 12}
    result = await _run(
        settings, lambda r: httpx.Response(200, json=body), {"query": "x", "start": 10}
    )
    assert result.page is not None and result.page.next_cursor is None


async def test_offset_mismatch_is_not_accepted(settings) -> None:
    with pytest.raises(UpstreamError):
        await _run(
            settings,
            lambda r: httpx.Response(200, json={**BODY, "start": 0}),
            {"query": "x", "start": 10},
        )


async def test_malformed_response_and_upstream_error(settings) -> None:
    with pytest.raises(UpstreamError):
        await _run(settings, lambda r: httpx.Response(200, json={"results": "no"}), {"query": "x"})
    with pytest.raises(UpstreamError):
        await _run(settings, lambda r: httpx.Response(503), {"query": "x"})


def test_options_are_bounded() -> None:
    for bad in (
        {"query": ""},
        {"query": "x", "count": 51},
        {"query": "x", "organisation": "A B"},
        {"query": "x", "url": "y"},
    ):
        with pytest.raises(ValidationError):
            GovUkSearchOptions.model_validate(bad)
