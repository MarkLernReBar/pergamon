"""Offline tests for SEC EDGAR XBRL Frames revenue screening."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.sec_revenue_screens import (
    RevenueScreenInput,
    SecRevenueScreensAdapter,
)

FRAME_CONTRACT = {
    "taxonomy": "us-gaap",
    "tag": "RevenueFromContractWithCustomerExcludingAssessedTax",
    "ccp": "CY2024",
    "uom": "USD",
    "data": [
        {
            "accn": "0000320193-24-000123",
            "cik": 320193,
            "entityName": "Apple Inc.",
            "loc": "US-CA",
            "start": "2023-10-01",
            "end": "2024-09-28",
            "val": 391035000000,
        },
        {
            "accn": "0001018724-25-000004",
            "cik": 1018724,
            "entityName": "AMAZON COM INC",
            "loc": "US-WA",
            "start": "2024-01-01",
            "end": "2024-12-31",
            "val": 637959000000,
        },
    ],
}

FRAME_REVENUES = {
    "taxonomy": "us-gaap",
    "tag": "Revenues",
    "ccp": "CY2024",
    "uom": "USD",
    "data": [
        # Duplicate CIK for Apple with lower/older figure — ASC 606 tag should win.
        {
            "accn": "0000320193-24-000123",
            "cik": 320193,
            "entityName": "Apple Inc.",
            "loc": "US-CA",
            "start": "2023-10-01",
            "end": "2024-09-28",
            "val": 390000000000,
        },
        {
            "accn": "0000002969-25-000050",
            "cik": 2969,
            "entityName": "AIR PRODUCTS AND CHEMICALS, INC.",
            "loc": "US-PA",
            "start": "2023-10-01",
            "end": "2024-09-30",
            "val": 12100600000,
        },
        {
            "accn": "0001193125-25-102079",
            "cik": 2098,
            "entityName": "ACME UNITED CORP",
            "loc": "US-CT",
            "start": "2024-01-01",
            "end": "2024-12-31",
            "val": 194489991,
        },
    ],
}

TICKERS = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    "1": {"cik_str": 1018724, "ticker": "AMZN", "title": "AMAZON COM INC"},
    "2": {"cik_str": 2969, "ticker": "APD", "title": "AIR PRODUCTS AND CHEMICALS, INC."},
}


def _make_adapter(handler) -> tuple[SecRevenueScreensAdapter, HttpGateway]:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return SecRevenueScreensAdapter(settings, http), http


def _sec_handler(calls: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if "RevenueFromContractWithCustomerExcludingAssessedTax" in url:
            return httpx.Response(200, json=FRAME_CONTRACT)
        if "/Revenues/USD/" in url:
            return httpx.Response(200, json=FRAME_REVENUES)
        if "SalesRevenueNet" in url:
            return httpx.Response(404)
        if "company_tickers.json" in url:
            return httpx.Response(200, json=TICKERS)
        return httpx.Response(404)

    return handler


async def test_revenue_screen_filters_deduplicates_and_caches() -> None:
    calls: list[str] = []
    adapter, http = _make_adapter(_sec_handler(calls))
    try:
        result = await call_adapter(
            adapter,
            "companies.search",
            {"min_revenue": 2_000_000_000, "year": 2024, "limit": 10},
        )
        assert result.data["total"] == 3
        assert result.data["total_filers_in_frame"] == 4
        companies = result.data["companies"]
        assert [c["ticker"] for c in companies] == ["AMZN", "AAPL", "APD"]
        # Apple kept the higher-priority ASC 606 tag figure
        assert companies[1]["revenue_usd"] == 391035000000
        assert companies[1]["xbrl_tag"] == "RevenueFromContractWithCustomerExcludingAssessedTax"
        assert "@" not in json.dumps(result.data)
        assert len(result.primitives) == 3

        # Second call hits in-memory cache with zero additional HTTP calls.
        before = len(calls)
        by_state = await call_adapter(
            adapter,
            "companies.search",
            {"state": "Pennsylvania", "year": 2024},
        )
        assert len(calls) == before
        assert by_state.data["total"] == 1
        assert by_state.data["companies"][0]["ticker"] == "APD"

        # Ticker/name search works too.
        by_ticker = await call_adapter(
            adapter,
            "companies.search",
            {"company_name": "AAPL", "year": 2024},
        )
        assert by_ticker.data["total"] == 1
        assert by_ticker.data["companies"][0]["cik"] == "0000320193"
    finally:
        await http.close()


async def test_unreadable_frame_raises() -> None:
    adapter, http = _make_adapter(lambda req: httpx.Response(200, json={"status": "ok"}))
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "companies.search", {"year": 2024})
    finally:
        await http.close()


def test_input_validation() -> None:
    with pytest.raises(ValidationError):
        RevenueScreenInput(min_revenue=500, max_revenue=100)
    with pytest.raises(ValidationError):
        RevenueScreenInput(year=1999)
    with pytest.raises(ValidationError):
        RevenueScreenInput(state="ZZ")
