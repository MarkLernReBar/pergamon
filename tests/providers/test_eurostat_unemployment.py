"""Eurostat unemployment.monthly: JSON-stat series, flags, gaps and request shape."""

from __future__ import annotations

from typing import NotRequired, TypedDict

import httpx
import pytest
from conftest import call_adapter
from pydantic import JsonValue, ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.markets_sources import EurostatAdapter, EurostatUnemploymentOptions


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


Series = TypedDict(
    "Series",
    {
        "version": str,
        "class": str,
        "label": str,
        "updated": str,
        "value": dict[str, JsonValue] | list[JsonValue],
        "id": list[str],
        "size": list[int],
        "dimension": dict[str, JsonValue],
        "status": NotRequired[dict[str, str]],
        "extension": NotRequired[dict[str, JsonValue]],
    },
)


def series_body(
    *,
    geo: str = "DE",
    geo_label: str = "Germany",
    months: list[str],
    value: dict[str, JsonValue] | list[JsonValue],
    status: dict[str, str] | None = None,
    age: str = "TOTAL",
) -> Series:
    def one(code: str, label: str) -> dict[str, JsonValue]:
        return {"category": {"index": {code: 0}, "label": {code: label}}}

    body: Series = {
        "version": "2.0",
        "class": "dataset",
        "label": "Unemployment by sex and age - monthly data",
        "updated": "2026-12-02T11:00:00+0100",
        "value": value,
        "id": ["freq", "s_adj", "age", "unit", "sex", "geo", "time"],
        "size": [1, 1, 1, 1, 1, 1, len(months)],
        "dimension": {
            "freq": one("M", "Monthly"),
            "s_adj": one("SA", "Seasonally adjusted data, not calendar adjusted data"),
            "age": one(age, "Total"),
            "unit": one("PC_ACT", "Percentage of population in the labour force"),
            "sex": one("T", "Total"),
            "geo": one(geo, geo_label),
            "time": {
                "category": {
                    "index": {month: position for position, month in enumerate(months)},
                    "label": {month: month for month in months},
                }
            },
        },
    }
    if status:
        body["status"] = status
        body["extension"] = {"status": {"label": {"p": "provisional", "b": "break in time series"}}}
    return body


def test_options_normalize_and_validate_months_and_geography() -> None:
    options = EurostatUnemploymentOptions.model_validate({"geo": "de", "start": "2023-01"})
    assert options.geo == "DE" and options.end is None
    for bad in (
        {"geo": "DE", "start": "2023-13"},
        {"geo": "DE", "start": "2023"},
        {"geo": "DE", "start": "2023-05", "end": "2023-04"},
        {"geo": "D", "start": "2023-01"},
        {"geo": "DE;x", "start": "2023-01"},
        {"geo": "DE", "start": "2023-01", "sex": "F"},
    ):
        with pytest.raises(ValidationError):
            EurostatUnemploymentOptions.model_validate(bad)


async def test_unemployment_monthly_reads_series_flags_zeros_and_gaps(settings) -> None:
    months = ["2023-01", "2023-02", "2023-03", "2023-04"]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/eurostat/api/dissemination/statistics/1.0/data/une_rt_m"
        params = request.url.params
        assert {key: params[key] for key in ("freq", "s_adj", "age", "unit", "sex", "geo")} == {
            "freq": "M",
            "s_adj": "SA",
            "age": "TOTAL",
            "unit": "PC_ACT",
            "sex": "T",
            "geo": "DE",
        }
        assert params["sinceTimePeriod"] == "2023-01"
        assert params["untilTimePeriod"] == "2023-04"
        # 2023-03 has no value and is absent; 2023-02 is an unrounded zero; 2023-04 is flagged.
        return httpx.Response(
            200,
            json=series_body(
                months=months,
                value={"0": 3.0517, "1": 0, "3": 3.1},
                status={"3": "p"},
            ),
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        EurostatAdapter(http),
        "unemployment.monthly",
        {"geo": "de", "start": "2023-01", "end": "2023-04"},
    )
    await http.close()

    rows = result.data["observations"]
    assert [(r["period"], r["value"], r["flag"]) for r in rows] == [
        ("2023-01", 3.0517, None),
        ("2023-02", 0.0, None),
        ("2023-04", 3.1, "p"),
    ]
    assert rows[2]["flag_label"] == "provisional"
    assert rows[0]["unit"] == "Percentage of population in the labour force"
    assert result.data["periods_without_values"] == ["2023-03"]
    assert result.data["geo"] == "DE" and result.data["geo_label"] == "Germany"
    assert result.data["series"]["age"] == {"code": "TOTAL", "label": "Total"}
    assert result.data["count"] == 3
    primitive = result.primitives[2]
    assert primitive.id == "eurostat:une_rt_m/DE/2023-04"
    assert primitive.value == 3.1
    assert primitive.observed_at is not None
    assert (primitive.observed_at.year, primitive.observed_at.month) == (2023, 4)
    assert primitive.dimensions["flag"] == "p"
    assert primitive.dimensions["s_adj"] == "SA"
    assert "une_rt_m" in result.source_urls[0] and "geo=DE" in result.source_urls[0]


async def test_unemployment_monthly_accepts_array_values_and_open_end(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "untilTimePeriod" not in request.url.params
        return httpx.Response(
            200,
            json=series_body(months=["2026-09", "2026-10"], value=[None, 3.9]),
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        EurostatAdapter(http), "unemployment.monthly", {"geo": "DE", "start": "2026-09"}
    )
    await http.close()
    assert [row["period"] for row in result.data["observations"]] == ["2026-10"]
    assert result.data["periods_without_values"] == ["2026-09"]


async def test_unemployment_monthly_unknown_geography_and_empty_series(settings) -> None:
    unknown = series_body(months=["2026-01"], value={})
    unknown["size"][5] = 0
    empty = series_body(months=["2026-01"], value={})
    bodies = iter([unknown, empty])
    http = gateway(settings, lambda request: httpx.Response(200, json=next(bodies)))
    adapter = EurostatAdapter(http)
    with pytest.raises(ResourceNotFound, match="Unknown Eurostat geography"):
        await call_adapter(adapter, "unemployment.monthly", {"geo": "ZZ", "start": "2026-01"})
    with pytest.raises(ResourceNotFound, match="No Eurostat unemployment values"):
        await call_adapter(adapter, "unemployment.monthly", {"geo": "DE", "start": "2026-01"})
    await http.close()


async def test_unemployment_monthly_rejects_a_different_series_than_requested(settings) -> None:
    http = gateway(
        settings,
        lambda request: httpx.Response(
            200,
            json=series_body(geo="FR", geo_label="France", months=["2026-01"], value={"0": 7.1}),
        ),
    )
    with pytest.raises(UpstreamError, match="geo=FR, expected DE"):
        await call_adapter(
            EurostatAdapter(http), "unemployment.monthly", {"geo": "DE", "start": "2026-01"}
        )
    await http.close()


async def test_unemployment_monthly_rejects_unexpected_series_dimensions(settings) -> None:
    body = series_body(months=["2024-01"], value=[3.2])
    body["id"].append("citizen")
    body["size"].append(1)
    body["dimension"]["citizen"] = {
        "category": {"index": {"TOTAL": 0}, "label": {"TOTAL": "Total"}}
    }
    http = gateway(settings, lambda request: httpx.Response(200, json=body))
    with pytest.raises(UpstreamError, match="unexpected JSON-stat dimensions"):
        await call_adapter(
            EurostatAdapter(http), "unemployment.monthly", {"geo": "DE", "start": "2024-01"}
        )
    await http.close()


async def test_unemployment_monthly_surfaces_upstream_errors(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(500, text="boom"))
    with pytest.raises(UpstreamError):
        await call_adapter(
            EurostatAdapter(http), "unemployment.monthly", {"geo": "DE", "start": "2026-01"}
        )
    await http.close()
