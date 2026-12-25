"""Market and economic indicators: Kraken, Coinbase Exchange, CoinGecko, Coinpaprika, DeFiLlama,
Eurostat and UN Comtrade."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    number_value,
    parse_datetime,
    primitive_id,
    text_value,
)
from pergamon.primitives import Observation
from pergamon.providers.base import EmptyOptions, SourceAdapter
from pergamon.providers.commerce_sources import InflationAdapter
from pergamon.providers.utils import as_object, unread_note

KRAKEN_HOSTS = ("api.kraken.com",)
COINBASE_HOSTS = ("api.exchange.coinbase.com",)
COINGECKO_HOSTS = ("api.coingecko.com",)
COINPAPRIKA_HOSTS = ("api.coinpaprika.com",)
DEFILLAMA_HOSTS = ("api.llama.fi",)
EUROSTAT_HOSTS = ("ec.europa.eu",)
COMTRADE_HOSTS = ("comtradeapi.un.org",)

_MONEY_CODES = {"USD", "EUR", "GBP", "JPY", "USDT", "USDC"}

_MAX_EUROSTAT_VALUES = 500


def _decimal(value: JsonValue | None) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _period_start(label: str) -> datetime | None:
    match = re.match(r"^(\d{4})", label)
    if match is None:
        return None
    year = int(match.group(1))
    if not 1000 <= year <= 9999:
        return None
    return datetime(year, 1, 1, tzinfo=UTC)


def _observation(
    provider: str,
    primitive: str,
    *,
    metric: str,
    value: float,
    unit: str | None,
    title: str,
    observed_at: datetime | None = None,
    dimensions: dict[str, JsonValue] | None = None,
) -> Observation:
    return Observation(
        id=primitive_id(provider, primitive),
        provider=provider,
        title=title,
        metric=metric,
        value=value,
        unit=unit,
        observed_at=observed_at,
        dimensions=dimensions or {},
    )


class KrakenTickerOptions(BaseModel, extra="forbid"):
    pair: str = Field(pattern=r"^[A-Z0-9]{3,12}$")


class KrakenAdapter(SourceAdapter):
    provider_id = "kraken"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Kraken",
            description="Public ticker data for crypto pairs traded on Kraken.",
            homepage="https://www.kraken.com",
            license="Kraken public market data under Kraken API terms",
            attribution="Kraken Exchange",
            capabilities=(
                CapabilityDescriptor(
                    id="crypto.ticker",
                    summary="Ticker price, bid, ask and 24h volume for a Kraken pair.",
                    input_model=KrakenTickerOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"crypto.ticker"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "crypto.ticker":
            return await self._ticker(cast(KrakenTickerOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _ticker(self, options: KrakenTickerOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.kraken.com/0/public/Ticker",
            allowed_hosts=KRAKEN_HOSTS,
            params={"pair": options.pair},
        )
        body = as_object(result.json(), context="Kraken response")
        errors = as_list(body.get("error")) or []
        if errors:
            raise UpstreamError(
                f"Kraken rejected ticker query: {text_value(errors[0]) or errors[0]}"
            )
        markets_obj = as_object(body.get("result"), context="Kraken result")
        unit = next((code for code in _MONEY_CODES if options.pair.endswith(code)), None)
        markets: list[dict[str, JsonValue]] = []
        observations: list[Observation] = []
        for market_key, raw in markets_obj.items():
            entry = as_dict(raw)
            if entry is None:
                continue
            last = as_list(entry.get("c")) or []
            volume = as_list(entry.get("v")) or []
            bids = as_list(entry.get("b")) or []
            asks = as_list(entry.get("a")) or []
            lows = as_list(entry.get("l")) or []
            highs = as_list(entry.get("h")) or []
            price = _decimal(last[0]) if last else None
            if price is None:
                continue
            markets.append(
                {
                    "pair": market_key,
                    "requested_pair": options.pair,
                    "price": price,
                    "bid": _decimal(bids[0]) if bids else None,
                    "ask": _decimal(asks[0]) if asks else None,
                    "volume_24h": _decimal(volume[1]) if len(volume) > 1 else None,
                    "low_24h": _decimal(lows[1]) if len(lows) > 1 else None,
                    "high_24h": _decimal(highs[1]) if len(highs) > 1 else None,
                    "open": _decimal(entry.get("o")),
                    "url": "https://www.kraken.com/prices",
                }
            )
            observations.append(
                _observation(
                    "kraken",
                    f"price/{market_key}",
                    metric="price",
                    value=price,
                    unit=unit,
                    title=f"Kraken last trade price for {market_key}",
                    dimensions={"pair": market_key, "requested_pair": options.pair},
                )
            )
        note = unread_note(
            len(markets_obj) - len(markets), len(markets_obj), context="the Kraken ticker"
        )
        if not markets:
            raise ResourceNotFound(f"No Kraken market data returned for {options.pair}")
        return AdapterResult(
            data={
                "pair": options.pair,
                "markets": cast(JsonValue, markets),
                "count": len(markets),
                **note,
            },
            source_urls=[result.url],
            primitives=observations,
            attribution="Kraken Exchange",
        )


class CoinbaseTickerOptions(BaseModel, extra="forbid"):
    product: str = Field(pattern=r"^[A-Z0-9-]{2,20}$")


class CoinbaseExchangeAdapter(SourceAdapter):
    provider_id = "coinbase-exchange"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Coinbase Exchange",
            description="Public ticker data for Coinbase Exchange products.",
            homepage="https://exchange.coinbase.com",
            license="Coinbase Exchange public market data under Coinbase Exchange API terms",
            attribution="Coinbase Exchange",
            capabilities=(
                CapabilityDescriptor(
                    id="crypto.spot",
                    summary="Spot price, bid, ask and 24h volume for a Coinbase product.",
                    input_model=CoinbaseTickerOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"crypto.spot"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "crypto.spot":
            return await self._ticker(cast(CoinbaseTickerOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _ticker(self, options: CoinbaseTickerOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.exchange.coinbase.com/products/{options.product}/ticker",
            allowed_hosts=COINBASE_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Unknown Coinbase Exchange product {options.product}")
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Coinbase response")
        price = _decimal(body.get("price"))
        if price is None:
            raise UpstreamError("Coinbase response has no price")
        observed_at = parse_datetime(body.get("time"))
        unit = next((code for code in _MONEY_CODES if options.product.endswith(code)), None)
        data: dict[str, JsonValue] = {
            "product": options.product,
            "price": price,
            "bid": _decimal(body.get("bid")),
            "ask": _decimal(body.get("ask")),
            "volume_24h": _decimal(body.get("volume")),
            "trade_id": number_value(body.get("trade_id")),
            "time": text_value(body.get("time")),
            "count": 1,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=[
                _observation(
                    "coinbase-exchange",
                    f"price/{options.product}",
                    metric="price",
                    value=price,
                    unit=unit,
                    title=f"Coinbase Exchange spot price for {options.product}",
                    observed_at=observed_at,
                    dimensions={"product": options.product},
                )
            ],
            attribution="Coinbase Exchange",
        )


class CoinGeckoPriceOptions(BaseModel, extra="forbid"):
    ids: str = Field(pattern=r"^[a-z0-9-]+(,[a-z0-9-]+)*$", max_length=120)
    currencies: str = Field(
        default="usd",
        pattern=r"^[a-z]{3,6}(-[a-z]{3,6})*(,[a-z]{3,6}(-[a-z]{3,6})*)*$",
        max_length=40,
    )

    @model_validator(mode="after")
    def _bounded(self) -> CoinGeckoPriceOptions:
        if len(self.ids.split(",")) > 5:
            raise ValueError("at most 5 coin ids per request")
        if len(self.currencies.split(",")) > 3:
            raise ValueError("at most 3 currencies per request")
        return self


class CoinGeckoAdapter(SourceAdapter):
    provider_id = "coingecko"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CoinGecko",
            description="Current crypto prices against fiat or stablecoin currencies.",
            homepage="https://www.coingecko.com",
            license="CoinGecko free public API; attribution required",
            attribution="CoinGecko",
            capabilities=(
                CapabilityDescriptor(
                    id="crypto.price",
                    summary="Simple price for CoinGecko ids (e.g. bitcoin) in up to 3 currencies.",
                    input_model=CoinGeckoPriceOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"crypto.price"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "crypto.price":
            return await self._price(cast(CoinGeckoPriceOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _price(self, options: CoinGeckoPriceOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.coingecko.com/api/v3/simple/price",
            allowed_hosts=COINGECKO_HOSTS,
            params={
                "ids": options.ids,
                "vs_currencies": options.currencies,
                "include_last_updated_at": "true",
            },
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="CoinGecko response")
        rows: list[dict[str, JsonValue]] = []
        observations: list[Observation] = []
        for coin_id, raw in body.items():
            entry = as_object(raw, context=f"CoinGecko price of {coin_id}")
            updated = entry.pop("last_updated_at", None)
            observed_at = (
                datetime.fromtimestamp(int(updated), tz=UTC) if isinstance(updated, int) else None
            )
            for currency, raw_price in entry.items():
                price = _decimal(raw_price)
                if price is None:
                    continue
                rows.append(
                    {
                        "id": coin_id,
                        "currency": currency,
                        "price": price,
                        "last_updated_at": updated,
                    }
                )
                observations.append(
                    _observation(
                        "coingecko",
                        f"price/{coin_id}/{currency}",
                        metric="price",
                        value=price,
                        unit=currency.upper(),
                        title=f"CoinGecko price of {coin_id} in {currency.upper()}",
                        observed_at=observed_at,
                        dimensions={"id": coin_id, "currency": currency},
                    )
                )
        if not rows:
            raise ResourceNotFound(f"No CoinGecko prices for {options.ids}")
        return AdapterResult(
            data={
                "ids": options.ids,
                "currencies": options.currencies,
                "prices": cast(JsonValue, rows),
                "count": len(rows),
            },
            source_urls=[result.url],
            primitives=observations,
            attribution="CoinGecko",
            cache_ttl_seconds=300,
        )


class CoinpaprikaAdapter(SourceAdapter):
    provider_id = "coinpaprika"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Coinpaprika",
            description="Global crypto market capitalization, volume and dominance.",
            homepage="https://api.coinpaprika.com",
            license="Coinpaprika public API; attribution required",
            attribution="Coinpaprika",
            capabilities=(
                CapabilityDescriptor(
                    id="crypto.global",
                    summary="Global crypto market cap, volume, bitcoin dominance and asset count.",
                    input_model=EmptyOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"crypto.global"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "crypto.global":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        result = await self._http.get(
            "https://api.coinpaprika.com/v1/global", allowed_hosts=COINPAPRIKA_HOSTS
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Coinpaprika response")
        metrics = [
            ("market_cap", "market_cap_usd", "market capitalization", "USD"),
            ("volume_24h", "volume_24h_usd", "24h trading volume", "USD"),
            ("bitcoin_dominance", "bitcoin_dominance_percentage", "bitcoin dominance", "%"),
            ("cryptocurrencies", "cryptocurrencies_number", "tracked cryptocurrencies", None),
        ]
        rows: list[dict[str, JsonValue]] = []
        observations: list[Observation] = []
        for metric, field, label, unit in metrics:
            value = _decimal(body.get(field))
            if value is None:
                continue
            rows.append({"metric": metric, "value": value, "unit": unit})
            observations.append(
                _observation(
                    "coinpaprika",
                    f"global/{metric}",
                    metric=metric,
                    value=value,
                    unit=unit,
                    title=f"Coinpaprika global {label}",
                    dimensions={"scope": "global"},
                )
            )
        if not rows:
            raise UpstreamError("Coinpaprika global response is empty")
        return AdapterResult(
            data={
                "market_cap_usd": _decimal(body.get("market_cap_usd")),
                "volume_24h_usd": _decimal(body.get("volume_24h_usd")),
                "bitcoin_dominance_percentage": _decimal(body.get("bitcoin_dominance_percentage")),
                "cryptocurrencies_number": number_value(body.get("cryptocurrencies_number")),
                "metrics": rows,
                "count": len(rows),
            },
            source_urls=[result.url],
            primitives=observations,
            attribution="Coinpaprika",
            cache_ttl_seconds=300,
        )


class DeFiChainOptions(BaseModel, extra="forbid"):
    chain: Literal[
        "ethereum",
        "solana",
        "tron",
        "bsc",
        "avalanche",
        "polygon",
        "arbitrum",
        "base",
        "optimism",
        "ton",
    ]
    points: int = Field(default=30, ge=1, le=500)


class DeFiLlamaAdapter(SourceAdapter):
    provider_id = "defillama"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="DeFiLlama",
            description="Total value locked (TVL) history for major blockchains.",
            homepage="https://defillama.com",
            license="DeFiLlama open API data",
            attribution="DefiLlama",
            capabilities=(
                CapabilityDescriptor(
                    id="defi.chain",
                    summary="Dated TVL history for an allowlisted chain; newest point is current.",
                    input_model=DeFiChainOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"defi.chain"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "defi.chain":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        return await self._chain(cast(DeFiChainOptions, options))

    async def _chain(self, options: DeFiChainOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.llama.fi/v2/historicalChainTvl/{options.chain}",
            allowed_hosts=DEFILLAMA_HOSTS,
        )
        ensure_success(result, provider=self.provider_id)
        history = as_list(result.json())
        if history is None:
            raise UpstreamError("DeFiLlama response is not an array")
        points = history[-options.points :]
        rows: list[dict[str, JsonValue]] = []
        observations: list[Observation] = []
        for entry in points:
            point = as_dict(entry)
            if point is None:
                continue
            tvl = _decimal(point.get("tvl"))
            date = point.get("date")
            if tvl is None or not isinstance(date, int):
                continue
            observed_at = datetime.fromtimestamp(date, tz=UTC)
            rows.append({"tvl_usd": tvl, "date": observed_at.isoformat()})
            observations.append(
                _observation(
                    "defillama",
                    f"tvl/{options.chain}/{date}",
                    metric="tvl",
                    value=tvl,
                    unit="USD",
                    title=f"DeFiLlama TVL for {options.chain} on {observed_at.date().isoformat()}",
                    observed_at=observed_at,
                    dimensions={"chain": options.chain},
                )
            )
        note = unread_note(len(points) - len(rows), len(points), context="the DeFiLlama history")
        if not rows:
            raise ResourceNotFound(f"No TVL history for DeFiLlama chain {options.chain}")
        data: dict[str, JsonValue] = {
            "chain": options.chain,
            "current_tvl_usd": rows[-1]["tvl_usd"],
            "current_observed_at": rows[-1]["date"],
            "history": cast(JsonValue, rows),
            "count": len(rows),
            **note,
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=observations,
            attribution="DefiLlama",
        )


class EurostatDataOptions(BaseModel, extra="forbid"):
    dataset: Literal["demo_pjan", "gov_10dd_edpt1"]
    geo: str = Field(pattern=r"^[A-Z0-9_]{2,10}$")
    time: str = Field(pattern=r"^\d{4}(-[A-Z0-9]+)?$")
    filters: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _bounded(self) -> EurostatDataOptions:
        allowed = {"freq", "unit", "age", "sex", "na_item", "sector"}
        unknown = set(self.filters) - allowed
        if unknown:
            raise ValueError(f"unknown Eurostat dimensions: {sorted(unknown)}")
        for key, value in self.filters.items():
            if not re.fullmatch(r"^[A-Za-z0-9_@.+-]{1,60}$", value):
                raise ValueError(f"invalid filter value for {key}")
        return self


_MONTH = r"^\d{4}-(0[1-9]|1[0-2])$"
_UNEMPLOYMENT_DATASET = "une_rt_m"
# The one series this operation reads: monthly, seasonally adjusted, total sex,
# ages 15-74 (code TOTAL), percentage of the labour force.
_UNEMPLOYMENT_SERIES = {
    "freq": "M",
    "s_adj": "SA",
    "age": "TOTAL",
    "unit": "PC_ACT",
    "sex": "T",
}


class EurostatUnemploymentOptions(BaseModel, extra="forbid"):
    geo: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{1,9}$")
    start: str = Field(pattern=_MONTH)
    end: str | None = Field(default=None, pattern=_MONTH)

    @model_validator(mode="after")
    def _normalize(self) -> EurostatUnemploymentOptions:
        self.geo = self.geo.upper()
        if self.end is not None and self.end < self.start:
            raise ValueError("end must not be before start")
        return self


class EurostatAdapter(InflationAdapter):
    provider_id = "eurostat"

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Eurostat",
            description="European population, government debt and inflation indicators.",
            homepage="https://ec.europa.eu/eurostat",
            license="Eurostat statistics reusable under CC BY 4.0",
            attribution="Eurostat / European Commission",
            capabilities=(
                CapabilityDescriptor(
                    id="macro.dataset",
                    summary="Filtered slice of an allowlisted Eurostat dataset.",
                    input_model=EurostatDataOptions,
                ),
                CapabilityDescriptor(
                    id="unemployment.monthly",
                    summary=(
                        "Monthly seasonally adjusted unemployment rate (total, ages 15-74, "
                        "percent of labour force) for one country or aggregate over a month range."
                    ),
                    input_model=EurostatUnemploymentOptions,
                ),
                *super().describe().capabilities,
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"macro.dataset", "unemployment.monthly", *super().primitive_capabilities()}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "unemployment.monthly":
            return await self._unemployment(cast(EurostatUnemploymentOptions, options))
        if capability_id != "macro.dataset":
            return await super().execute(capability_id, options, request_id=request_id)
        return await self._dataset(cast(EurostatDataOptions, options))

    async def _unemployment(self, options: EurostatUnemploymentOptions) -> AdapterResult:
        params: dict[str, str] = {
            "format": "JSON",
            "lang": "EN",
            **_UNEMPLOYMENT_SERIES,
            "geo": options.geo,
            "sinceTimePeriod": options.start,
        }
        if options.end is not None:
            params["untilTimePeriod"] = options.end
        result = await self._http.get(
            f"https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{_UNEMPLOYMENT_DATASET}",
            allowed_hosts=EUROSTAT_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Eurostat response")
        data, observations = _eurostat_unemployment(body, options)
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=observations,
            attribution="Eurostat / European Commission",
            cache_ttl_seconds=86_400,
        )

    async def _dataset(self, options: EurostatDataOptions) -> AdapterResult:
        params: dict[str, str] = {
            "format": "JSON",
            "lang": "EN",
            "geo": options.geo,
            "time": options.time,
        }
        params.update(options.filters)
        result = await self._http.get(
            f"https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/{options.dataset}",
            allowed_hosts=EUROSTAT_HOSTS,
            params=params,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Unknown Eurostat dataset {options.dataset}")
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Eurostat response")
        rows, observations = _eurostat_observations(body, options.dataset)
        if not rows:
            raise ResourceNotFound(
                f"No Eurostat values for {options.dataset} {options.geo} {options.time}"
            )
        if len(rows) > _MAX_EUROSTAT_VALUES:
            raise UpstreamError(
                f"Eurostat slice exceeded {_MAX_EUROSTAT_VALUES} values; add filters"
            )
        data: dict[str, JsonValue] = {
            "dataset": options.dataset,
            "label": text_value(body.get("label")),
            "geo": options.geo,
            "time": options.time,
            "observations": cast(JsonValue, rows),
            "count": len(rows),
        }
        return AdapterResult(
            data=data,
            source_urls=[result.url],
            primitives=observations,
            attribution="Eurostat / European Commission",
            cache_ttl_seconds=604_800,
        )


def _eurostat_observations(
    body: dict[str, JsonValue], dataset: str
) -> tuple[list[dict[str, JsonValue]], list[Observation]]:
    raw_dims = as_list(body.get("id")) or []
    raw_sizes = as_list(body.get("size")) or []
    values = as_object(body.get("value"), context="Eurostat values")
    dimension = as_object(body.get("dimension"), context="Eurostat dimensions")
    dims = [name for name in raw_dims if isinstance(name, str)]
    sizes = [size for size in raw_sizes if isinstance(size, int)]
    if not values:
        return [], []
    if not dims or len(dims) != len(sizes):
        raise UpstreamError("Eurostat response has unexpected JSON-stat dimensions")
    code_tables: dict[str, dict[int, str]] = {}
    label_tables: dict[str, dict[int, str]] = {}
    for name, raw_info in dimension.items():
        if not isinstance(name, str):
            continue
        info = as_object(raw_info, context="Eurostat dimension")
        categories = as_object(info.get("category"), context="Eurostat category")
        index_map = as_object(categories.get("index"), context="Eurostat index")
        labels = as_object(categories.get("label"), context="Eurostat label")
        for code, raw_index in index_map.items():
            index = number_value(raw_index)
            if index is None or not isinstance(code, str):
                continue
            position = int(index)
            code_tables.setdefault(name, {})[position] = code
            label_tables.setdefault(name, {})[position] = text_value(labels.get(code)) or code
    rows: list[dict[str, JsonValue]] = []
    observations: list[Observation] = []
    for raw_key, raw_value in values.items():
        value = number_value(raw_value)
        if value is None or not isinstance(raw_key, str) or not raw_key.isdigit():
            continue
        flat = int(raw_key)
        codes: list[str] = []
        label_path: list[str] = []
        stride = 1
        for dim, size in zip(reversed(dims), reversed(sizes), strict=True):
            dim_index = (flat // stride) % size if size > 0 else 0
            stride *= max(size, 1)
            codes.append(code_tables.get(dim, {}).get(dim_index, str(dim_index)))
            label_path.append(label_tables.get(dim, {}).get(dim_index, codes[-1]))
        codes.reverse()
        label_path.reverse()
        dim_labels = dict(zip(dims, label_path, strict=True))
        time_label = dim_labels.get("time", "")
        rows.append(
            {
                "value": value,
                "unit": dim_labels.get("unit"),
                "time": time_label,
                "dimensions": cast(JsonValue, dim_labels),
            }
        )
        observations.append(
            _observation(
                "eurostat",
                f"{dataset}/{'/'.join(codes)}",
                metric=dataset,
                value=value,
                unit=dim_labels.get("unit"),
                title=f"Eurostat {text_value(body.get('label')) or dataset}: {dim_labels!s}",
                observed_at=_period_start(time_label),
                dimensions={"dataset": dataset, **dim_labels},
            )
        )
    if not rows:
        raise UpstreamError("Eurostat sent values that could not be read")
    return rows, observations


def _eurostat_categories(
    dimension: dict[str, JsonValue], name: str
) -> tuple[dict[str, int], dict[str, str]]:
    info = as_object(dimension.get(name), context=f"Eurostat dimension {name}")
    categories = as_object(info.get("category"), context=f"Eurostat category {name}")
    raw_index = as_object(categories.get("index"), context=f"Eurostat index {name}")
    raw_labels = as_object(categories.get("label"), context=f"Eurostat label {name}")
    index = {
        code: int(position)
        for code, raw in raw_index.items()
        if (position := number_value(raw)) is not None
    }
    return index, {code: text_value(raw_labels.get(code)) or code for code in index}


def _eurostat_unemployment(
    body: dict[str, JsonValue], options: EurostatUnemploymentOptions
) -> tuple[JsonValue, list[Observation]]:
    dims = [name for name in as_list(body.get("id")) or [] if isinstance(name, str)]
    sizes = [size for size in as_list(body.get("size")) or [] if isinstance(size, int)]
    expected_dims = {"geo", "time", *_UNEMPLOYMENT_SERIES}
    if len(dims) != len(sizes) or len(dims) != len(expected_dims) or set(dims) != expected_dims:
        raise UpstreamError("Eurostat response has unexpected JSON-stat dimensions")
    dimension = as_object(body.get("dimension"), context="Eurostat dimensions")
    size_of = dict(zip(dims, sizes, strict=True))
    if size_of["geo"] == 0:
        raise ResourceNotFound(f"Unknown Eurostat geography {options.geo}")
    if any(size != 1 for name, size in size_of.items() if name != "time"):
        raise UpstreamError("Eurostat response holds more than one series; expected one")
    # Every non-time dimension has exactly one category, so the flat value key is the time index.
    fixed: dict[str, tuple[str, str]] = {}
    for name in dims:
        if name == "time":
            continue
        index, labels = _eurostat_categories(dimension, name)
        code = next(iter(index), "")
        expected = options.geo if name == "geo" else _UNEMPLOYMENT_SERIES[name]
        if code != expected:
            raise UpstreamError(f"Eurostat returned {name}={code}, expected {expected}")
        fixed[name] = (code, labels[code])
    time_index, _ = _eurostat_categories(dimension, "time")
    periods = {position: code for code, position in time_index.items()}
    raw_values = body.get("value")
    values: dict[str, JsonValue] = (
        {str(i): item for i, item in enumerate(raw_values) if item is not None}
        if isinstance(raw_values, list)
        else as_object(raw_values, context="Eurostat values")
    )
    raw_status = body.get("status")
    flags = raw_status if isinstance(raw_status, dict) else {}
    extension = body.get("extension")
    flag_labels: dict[str, JsonValue] = {}
    if isinstance(extension, dict) and isinstance(extension.get("status"), dict):
        status_ext = cast(dict[str, JsonValue], extension["status"])
        if isinstance(status_ext.get("label"), dict):
            flag_labels = cast(dict[str, JsonValue], status_ext["label"])
    dataset_label = text_value(body.get("label")) or _UNEMPLOYMENT_DATASET
    geo_code, geo_label = fixed["geo"]
    unit_label = fixed["unit"][1]
    rows: list[dict[str, JsonValue]] = []
    observations: list[Observation] = []
    for position in sorted(periods):
        period = periods[position]
        value = number_value(values.get(str(position)))
        if value is None:
            continue
        flag = text_value(flags.get(str(position)))
        flag_label = text_value(flag_labels.get(flag)) if flag else None
        rows.append(
            {
                "period": period,
                "date": f"{period}-01",
                "value": value,
                "unit": unit_label,
                "flag": flag,
                "flag_label": flag_label,
            }
        )
        dimensions: dict[str, JsonValue] = {
            "dataset": _UNEMPLOYMENT_DATASET,
            "geo": geo_code,
            "geo_label": geo_label,
            "period": period,
            "flag": flag,
            "flag_label": flag_label,
            **{name: code for name, (code, _) in fixed.items() if name != "geo"},
        }
        observations.append(
            _observation(
                "eurostat",
                f"{_UNEMPLOYMENT_DATASET}/{geo_code}/{period}",
                metric="unemployment_rate_monthly_sa",
                value=value,
                unit=unit_label,
                title=f"{geo_label} unemployment rate {period}",
                observed_at=datetime(int(period[:4]), int(period[5:7]), 1, tzinfo=UTC),
                dimensions=dimensions,
            )
        )
    if values and not rows:
        raise UpstreamError("Eurostat sent unemployment values that could not be read")
    if not rows:
        raise ResourceNotFound(
            f"No Eurostat unemployment values for {options.geo} from {options.start}"
            + (f" to {options.end}" if options.end else "")
        )
    covered = {row["period"] for row in rows}
    data: dict[str, JsonValue] = {
        "dataset": _UNEMPLOYMENT_DATASET,
        "label": dataset_label,
        "updated": text_value(body.get("updated")),
        "geo": geo_code,
        "geo_label": geo_label,
        "series": {name: {"code": code, "label": label} for name, (code, label) in fixed.items()},
        "start": options.start,
        "end": options.end,
        "observations": cast(JsonValue, rows),
        "count": len(rows),
        "periods_without_values": [p for _, p in sorted(periods.items()) if p not in covered],
    }
    return data, observations


class TradePreviewOptions(BaseModel, extra="forbid"):
    reporter_code: int = Field(ge=0, le=999)
    year: int = Field(ge=2018, le=2030)
    flow: Literal["M", "X"] = "M"
    cmd_code: str = Field(default="ALL", pattern=r"^[A-Z0-9]{1,6}$")
    partner_code: int = Field(default=0, ge=0, le=999)
    max_records: int = Field(default=25, ge=1, le=100)


class ComtradeAdapter(SourceAdapter):
    provider_id = "comtrade"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="UN Comtrade",
            description="Bilateral trade flows from the UN Comtrade public preview API.",
            homepage="https://comtradeplus.un.org",
            license="UN Comtrade data under UN terms; public preview limited",
            attribution="United Nations Comtrade",
            capabilities=(
                CapabilityDescriptor(
                    id="trade.preview",
                    summary=(
                        "How much a country exports or imports of an HS commodity, such as cars, "
                        "by year."
                    ),
                    input_model=TradePreviewOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"trade.preview"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "trade.preview":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        return await self._preview(cast(TradePreviewOptions, options))

    async def _preview(self, options: TradePreviewOptions) -> AdapterResult:
        result = await self._http.get(
            "https://comtradeapi.un.org/public/v1/preview/C/A/HS",
            allowed_hosts=COMTRADE_HOSTS,
            params={
                "reporterCode": options.reporter_code,
                "period": options.year,
                "cmdCode": options.cmd_code,
                "flowCode": options.flow,
                "partnerCode": options.partner_code,
                "maxRecords": options.max_records,
            },
        )
        if result.status_code == 404:
            raise ResourceNotFound("UN Comtrade returned no preview rows")
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Comtrade response")
        raw_rows = as_list(body.get("data"))
        if raw_rows is None:
            raise UpstreamError("UN Comtrade response has no data array")
        rows: list[dict[str, JsonValue]] = []
        observations: list[Observation] = []
        for raw in raw_rows:
            entry = as_dict(raw)
            if entry is None:
                continue
            value = _decimal(entry.get("primaryValue"))
            if value is None:
                continue
            year = int(options.year)
            record: dict[str, JsonValue] = {
                "reporter_code": number_value(entry.get("reporterCode")),
                "flow": text_value(entry.get("flowCode")) or options.flow,
                "partner_code": number_value(entry.get("partnerCode")),
                "partner": text_value(entry.get("partnerDesc")),
                "cmd_code": text_value(entry.get("cmdCode")),
                "cmd": text_value(entry.get("cmdDesc")),
                "value_usd": value,
                "net_weight_kg": _decimal(entry.get("netWgt")),
                "period": text_value(entry.get("period")),
                "url": "https://comtradeplus.un.org",
            }
            rows.append(record)
            cmd = record["cmd_code"] or options.cmd_code
            partner = record["partner_code"]
            partner_code = (
                int(partner) if isinstance(partner, float) and partner.is_integer() else partner
            )
            observations.append(
                _observation(
                    "comtrade",
                    f"trade_value/{options.reporter_code}/{year}/{record['flow']}/{partner_code}/{cmd}",
                    metric="trade_value",
                    value=value,
                    unit="USD",
                    title=f"UN Comtrade {record['flow']} of {cmd} by {options.reporter_code}",
                    observed_at=datetime(year, 12, 31, tzinfo=UTC),
                    dimensions={
                        "reporter_code": options.reporter_code,
                        "year": year,
                        "flow": record["flow"],
                        "partner_code": partner_code,
                        "cmd_code": cmd,
                    },
                )
            )
        note = unread_note(len(raw_rows) - len(rows), len(raw_rows), context="UN Comtrade")
        if not rows:
            raise ResourceNotFound(
                f"No UN Comtrade preview rows for reporter {options.reporter_code}, {options.year}"
            )
        return AdapterResult(
            data={
                "reporter_code": options.reporter_code,
                "year": options.year,
                "flows": cast(JsonValue, rows),
                "count": len(rows),
                **note,
            },
            source_urls=[result.url],
            primitives=observations,
            attribution="United Nations Comtrade",
            cache_ttl_seconds=604_800,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        KrakenAdapter(http),
        CoinbaseExchangeAdapter(http),
        CoinGeckoAdapter(http),
        CoinpaprikaAdapter(http),
        DeFiLlamaAdapter(http),
        EurostatAdapter(http),
        ComtradeAdapter(http),
    ]
