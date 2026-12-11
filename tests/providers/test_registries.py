from __future__ import annotations

import httpx

from pergamon.http import HttpGateway
from pergamon.providers.registries import (
    GLEIFAdapter,
    GLEIFSearchOptions,
    WorldBankAdapter,
    WorldBankSeriesOptions,
)


async def test_worldbank_series_reads_metadata_and_observations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/country/US/indicator/SP.POP.TOTL"
        return httpx.Response(
            200,
            json=[
                {"page": 1, "pages": 2, "total": 2},
                [{"date": "2024", "value": 100}],
            ],
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await WorldBankAdapter(http).execute(
        "indicators.series",
        WorldBankSeriesOptions(country="US", indicator="SP.POP.TOTL", per_page=1),
        request_id="test",
    )
    await http.close()
    assert result.data["observations"] == [{"date": "2024", "value": 100}]
    assert result.page is not None
    assert result.page.next_cursor == "2"


async def test_gleif_search_uses_fulltext_filter(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["filter[fulltext]"] == "Example Corp"
        return httpx.Response(
            200,
            json={
                "data": [{"id": "529900T8BM49AURSDO55"}],
                "meta": {"pagination": {"total": 1, "currentPage": 1, "lastPage": 1}},
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await GLEIFAdapter(http).execute(
        "lei-records.search",
        GLEIFSearchOptions(query="Example Corp", limit=1),
        request_id="test",
    )
    await http.close()
    assert result.data["records"] == [{"id": "529900T8BM49AURSDO55"}]
