"""Deterministic tests for the markets_sources provider slice."""

from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.markets_sources import (
    CoinbaseExchangeAdapter,
    CoinGeckoAdapter,
    CoinGeckoPriceOptions,
    CoinpaprikaAdapter,
    ComtradeAdapter,
    DeFiLlamaAdapter,
    EurostatAdapter,
    EurostatDataOptions,
    KrakenAdapter,
    TradePreviewOptions,
    build_adapters,
)


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def test_build_adapters_registers_seven_provider_slices(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json={}))
    adapters = build_adapters(http)
    assert [adapter.provider_id for adapter in adapters] == [
        "kraken",
        "coinbase-exchange",
        "coingecko",
        "coinpaprika",
        "defillama",
        "eurostat",
        "comtrade",
    ]


async def test_kraken_ticker_parses_public_ticker(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.kraken.com"
        assert request.url.path == "/0/public/Ticker"
        assert request.url.params["pair"] == "XBTUSD"
        return httpx.Response(
            200,
            json={
                "error": [],
                "result": {
                    "XXBTZUSD": {
                        "a": ["48096.30000", "2", "2.000"],
                        "b": ["48096.20000", "1", "1.000"],
                        "c": ["48096.30000", "0.03211315"],
                        "v": ["2515.98609427", "4721.11094309"],
                        "p": ["47526.65430", "47100.52097"],
                        "t": [73504, 138015],
                        "l": ["46915.10000", "45623.80000"],
                        "h": ["48184.20000", "48184.20000"],
                        "o": "46932.10000",
                    }
                },
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(KrakenAdapter(http), "crypto.ticker", {"pair": "XBTUSD"})
    await http.close()

    market = result.data["markets"][0]
    assert market["price"] == 48096.3
    assert market["open"] == 46932.1
    assert market["volume_24h"] == 4721.11094309
    assert result.data["count"] == 1
    assert result.primitives[0].id == "kraken:price/XXBTZUSD"
    assert result.primitives[0].unit == "USD"
    assert result.primitives[0].metric == "price"


async def test_kraken_rejects_upstream_error_payload(settings) -> None:
    http = gateway(
        settings,
        lambda request: httpx.Response(
            200, json={"error": ["EQuery:Unknown asset pair"], "result": {}}
        ),
    )
    with pytest.raises(UpstreamError, match="Unknown asset pair"):
        await call_adapter(KrakenAdapter(http), "crypto.ticker", {"pair": "NOPE"})
    await http.close()


async def test_coinbase_ticker_maps_strings_and_time(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/products/BTC-USD/ticker"
        return httpx.Response(
            200,
            json={
                "ask": "48099.41",
                "bid": "48099.4",
                "volume": "7646.60538146",
                "trade_id": 1183710865,
                "price": "48099.41",
                "time": "2026-12-12T15:05:02.075869Z",
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        CoinbaseExchangeAdapter(http), "crypto.spot", {"product": "BTC-USD"}
    )
    await http.close()

    assert result.data["price"] == 48099.41
    assert result.data["count"] == 1
    assert result.primitives[0].unit == "USD"
    assert result.primitives[0].observed_at is not None
    assert result.primitives[0].dimensions == {"product": "BTC-USD"}


async def test_coinbase_unknown_product_maps_to_not_found(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(404, json={"message": "NotFound"}))
    with pytest.raises(ResourceNotFound, match="UNKNOWN-PAIR"):
        await call_adapter(
            CoinbaseExchangeAdapter(http), "crypto.spot", {"product": "UNKNOWN-PAIR"}
        )
    await http.close()


async def test_coingecko_price_expands_ids_and_uses_timestamp(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["ids"] == "bitcoin"
        assert request.url.params["vs_currencies"] == "usd"
        assert request.url.params["include_last_updated_at"] == "true"
        return httpx.Response(
            200,
            json={"bitcoin": {"usd": 48037, "last_updated_at": 1797087859}},
        )

    http = gateway(settings, handler)
    result = await call_adapter(CoinGeckoAdapter(http), "crypto.price", {"ids": "bitcoin"})
    await http.close()

    row = result.data["prices"][0]
    assert row["price"] == 48037
    assert result.data["count"] == 1
    assert result.primitives[0].unit == "USD"
    assert result.primitives[0].observed_at is not None
    assert result.cache_ttl_seconds == 300


def test_coingecko_price_options_bound_request_size() -> None:
    with pytest.raises(ValidationError, match="at most 5 coin ids"):
        CoinGeckoPriceOptions.model_validate(
            {"ids": "bitcoin,ethereum,solana,cardano,dogecoin,monero"}
        )
    with pytest.raises(ValidationError, match="at most 3 currencies"):
        CoinGeckoPriceOptions.model_validate({"ids": "bitcoin", "currencies": "usd,eur,gbp,jpy"})
    with pytest.raises(ValidationError):
        CoinGeckoPriceOptions.model_validate({"ids": "bitcoin", "extra": "nope"})


async def test_coinpaprika_global_yields_four_observations(settings) -> None:
    http = gateway(
        settings,
        lambda request: httpx.Response(
            200,
            json={
                "market_cap_usd": 1824967775549,
                "volume_24h_usd": 58713740886,
                "bitcoin_dominance_percentage": 52.99,
                "cryptocurrencies_number": 11521,
            },
        ),
    )
    result = await call_adapter(CoinpaprikaAdapter(http), "crypto.global", {})
    await http.close()

    assert result.data["count"] == 4
    assert len(result.primitives) == 4
    metrics = {obs.metric: obs for obs in result.primitives}
    assert metrics["market_cap"].unit == "USD"
    assert metrics["market_cap"].value == 1824967775549
    assert metrics["bitcoin_dominance"].unit == "%"


async def test_defillama_chain_reads_dated_tvl_points(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/historicalChainTvl/ethereum"
        return httpx.Response(
            200,
            json=[
                {"date": 1796950000, "tvl": 13000000000},
                {"date": 1797033600, "tvl": 13658808874},
                {"date": 1797082847, "tvl": 13753320790},
            ],
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        DeFiLlamaAdapter(http), "defi.chain", {"chain": "ethereum", "points": 3}
    )
    await http.close()

    assert result.data["current_tvl_usd"] == 13753320790
    assert result.data["count"] == 3
    assert len(result.primitives) == 3
    primitive = result.primitives[-1]
    assert primitive.id == "defillama:tvl/ethereum/1797082847"
    assert primitive.unit == "USD"
    assert primitive.observed_at is not None


async def test_defillama_missing_history_is_not_found(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json=[]))
    with pytest.raises(ResourceNotFound, match="TVL history"):
        await call_adapter(DeFiLlamaAdapter(http), "defi.chain", {"chain": "solana"})
    await http.close()


def test_eurostat_options_allowlist_blocks_unknown_dimensions() -> None:
    with pytest.raises(ValidationError, match="unknown Eurostat dimensions"):
        EurostatDataOptions.model_validate(
            {"dataset": "demo_pjan", "geo": "DE", "time": "2023", "filters": {"weapon": "X"}}
        )
    with pytest.raises(ValidationError, match="invalid filter value"):
        EurostatDataOptions.model_validate(
            {"dataset": "demo_pjan", "geo": "DE", "time": "2023", "filters": {"unit": "..\\\\"}}
        )
    with pytest.raises(ValidationError):
        EurostatDataOptions.model_validate({"dataset": "economy_gdp", "geo": "DE", "time": "2023"})
    with pytest.raises(ValidationError):
        TradePreviewOptions.model_validate({"reporter_code": 842, "year": 2019, "side": "M"})


async def test_eurostat_jsonstat_values_become_observations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/eurostat/api/dissemination/statistics/1.0/data/demo_pjan"
        assert request.url.params["geo"] == "DE"
        assert request.url.params["time"] == "2023"
        return httpx.Response(
            200,
            json={
                "version": "2.0",
                "class": "dataset",
                "label": "Population on 1 January by age and sex",
                "value": {"0": 83118501},
                "id": ["freq", "unit", "age", "sex", "geo", "time"],
                "size": [1, 1, 1, 1, 1, 1],
                "dimension": {
                    "freq": {"category": {"index": {"A": 0}, "label": {"A": "Annual"}}},
                    "unit": {"category": {"index": {"NR": 0}, "label": {"NR": "Persons"}}},
                    "age": {"category": {"index": {"TOTAL": 0}, "label": {"TOTAL": "Total"}}},
                    "sex": {"category": {"index": {"T": 0}, "label": {"T": "Total"}}},
                    "geo": {"category": {"index": {"DE": 0}, "label": {"DE": "Germany"}}},
                    "time": {"category": {"index": {"2023": 0}, "label": {"2023": "2023"}}},
                },
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        EurostatAdapter(http),
        "macro.dataset",
        {"dataset": "demo_pjan", "geo": "DE", "time": "2023"},
    )
    await http.close()

    row = result.data["observations"][0]
    assert row["value"] == 83118501
    assert row["unit"] == "Persons"
    assert row["dimensions"]["geo"] == "Germany"
    assert result.data["count"] == 1
    primitive = result.primitives[0]
    assert primitive.id.startswith("eurostat:demo_pjan/")
    assert primitive.observed_at is not None and primitive.observed_at.year == 2023
    assert primitive.metric == "demo_pjan"


async def test_comtrade_preview_builds_trade_value_observations(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/public/v1/preview/C/A/HS"
        assert request.url.params["reporterCode"] == "842"
        assert request.url.params["period"] == "2023"
        assert request.url.params["maxRecords"] == "25"
        return httpx.Response(
            200,
            json={
                "count": 1,
                "data": [
                    {
                        "refYear": 2023,
                        "period": "2023",
                        "reporterCode": 842,
                        "flowCode": "M",
                        "partnerCode": 0,
                        "partnerDesc": None,
                        "cmdCode": "90",
                        "cmdDesc": None,
                        "primaryValue": 118320237701.0,
                        "netWgt": 123456.0,
                    }
                ],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        ComtradeAdapter(http),
        "trade.preview",
        {"reporter_code": 842, "year": 2023, "flow": "M", "cmd_code": "90"},
    )
    await http.close()

    assert result.data["count"] == 1
    flow = result.data["flows"][0]
    assert flow["value_usd"] == 118320237701.0
    assert flow["net_weight_kg"] == 123456.0
    primitive = result.primitives[0]
    assert primitive.id == "comtrade:trade_value/842/2023/M/0/90"
    assert primitive.unit == "USD"
    assert primitive.observed_at is not None and primitive.observed_at.year == 2023


async def test_comtrade_empty_rows_are_not_found(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json={"count": 0, "data": []}))
    with pytest.raises(ResourceNotFound, match="preview rows"):
        await call_adapter(
            ComtradeAdapter(http),
            "trade.preview",
            {"reporter_code": 999, "year": 2023, "flow": "X"},
        )
    await http.close()


TRADE = {"reporter_code": 999, "year": 2023, "flow": "X"}
MACRO = {"dataset": "demo_pjan", "geo": "DE", "time": "2023"}


@pytest.mark.parametrize(
    ("adapter_type", "capability", "options", "body"),
    [
        (KrakenAdapter, "crypto.ticker", {"pair": "XBTUSD"}, {"error": [], "result": {"X": {}}}),
        (CoinGeckoAdapter, "crypto.price", {"ids": "bitcoin"}, {"message": "busy"}),
        (DeFiLlamaAdapter, "defi.chain", {"chain": "solana"}, {"message": "busy"}),
        (DeFiLlamaAdapter, "defi.chain", {"chain": "solana"}, [{"day": 1, "value": 2}]),
        (EurostatAdapter, "macro.dataset", MACRO, {"value": {"0": 1.0}, "dimension": {}}),
        (ComtradeAdapter, "trade.preview", TRADE, {"message": "busy"}),
        (ComtradeAdapter, "trade.preview", TRADE, {"data": [{"value": 1}]}),
    ],
)
async def test_a_changed_answer_is_not_reported_as_not_found(
    settings, adapter_type, capability, options, body
) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json=body))
    with pytest.raises(UpstreamError):
        await call_adapter(adapter_type(http), capability, options)
    await http.close()


async def test_true_empty_market_answers_are_not_found(settings) -> None:
    for adapter_type, capability, options, body in (
        (CoinGeckoAdapter, "crypto.price", {"ids": "nocoin"}, {}),
        (CoinGeckoAdapter, "crypto.price", {"ids": "bitcoin"}, {"bitcoin": {}}),
        (EurostatAdapter, "macro.dataset", MACRO, {"value": {}, "dimension": {}}),
    ):
        http = gateway(settings, lambda request, body=body: httpx.Response(200, json=body))
        with pytest.raises(ResourceNotFound):
            await call_adapter(adapter_type(http), capability, options)
        await http.close()


async def test_coingecko_refusal_is_not_read_as_a_price(settings) -> None:
    body = {"status": {"error_code": 429}}
    http = gateway(settings, lambda request: httpx.Response(403, json=body))
    with pytest.raises(UpstreamError):
        await call_adapter(CoinGeckoAdapter(http), "crypto.price", {"ids": "bitcoin"})
    await http.close()
