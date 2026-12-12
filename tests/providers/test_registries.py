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


async def test_worldbank_same_year_different_indicators_have_distinct_identities(settings):
    from pergamon.mappers_government import worldbank_observations

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["date"] == "2019"
        code = request.url.path.split("/")[-1]
        observation = {"date": "2019", "indicator": {"id": code}, "value": 120}
        return httpx.Response(200, json=[{"total": 1}, [observation]])

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    records = []
    try:
        for code in ("SP.POP.TOTL", "NY.GDP.MKTP.CD"):
            options = WorldBankSeriesOptions(country="ca", indicator=code, year=2019)
            result = await WorldBankAdapter(http).execute(
                "indicators.series", options, request_id="test"
            )
            (record,) = worldbank_observations(
                "worldbank", "indicators.series", result.data, options.model_dump()
            )
            assert record.id == f"worldbank:{code}:CA:2019"
            assert record.identifiers["indicator"] == code
            records.append(record)
    finally:
        await http.close()
    assert records[0].id != records[1].id
