"""Public companies by revenue, from invented SEC frames files."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.government import SECAdapter

REVENUES = "Revenues"
SALES = "RevenueFromContractWithCustomerExcludingAssessedTax"


def fact(cik: int, name: str, value: Any, **changes: Any) -> dict[str, Any]:
    return {
        "accn": f"0000000001-26-{cik:06d}",
        "cik": cik,
        "entityName": name,
        "loc": "US-OH",
        "start": "2025-01-01",
        "end": "2025-12-31",
        "val": value,
        **changes,
    }


def frame(label: str, *facts: Any, **changes: Any) -> dict[str, Any]:
    return {
        "taxonomy": "us-gaap",
        "tag": label,
        "ccp": "CY2025",
        "uom": "USD",
        "pts": len(facts),
        "data": list(facts),
        **changes,
    }


TICKERS = {
    "0": {"cik_str": 11, "ticker": "BRCH", "title": "Birch Mills Inc"},
    "1": {"cik_str": 11, "ticker": "BRCHP", "title": "Birch Mills Inc"},
    "2": {"cik_str": 13, "ticker": "OAKF", "title": "Oak Freight Co"},
    "3": {"cik_str": 14, "ticker": "ELMF", "title": "Elm Foods Corp"},
}
FILES = {
    SALES: frame(
        SALES,
        fact(11, "BIRCH MILLS INC", 2_100_000_000),
        fact(10, "BIRCH MILLS OPERATING LLC", 2_500_000_000),
        fact(13, "OAK FREIGHT CO", 900_000_000, loc="US-TX"),
        # A company that moved its year end reports a short period.
        fact(14, "ELM FOODS CORP", 5_000_000_000, start="2025-06-01"),
        fact(15, "UNREADABLE CO", None),
    ),
    REVENUES: frame(
        REVENUES,
        fact(11, "BIRCH MILLS INC", 2_500_000_000),
        fact(12, "PRIVATE BONDS LLC", 3_000_000_000),
    ),
}


def adapter(settings: Settings, files: dict[str, Any], asked: list[str]) -> SECAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json=TICKERS)
        found = files.get(request.url.path.split("/")[-3])
        return httpx.Response(200, json=found) if found else httpx.Response(404)

    known = settings.model_copy(update={"contact_email": "contact@example.com"})
    http = HttpGateway(known, transport=httpx.MockTransport(handler), resolve_dns=False)
    return SECAdapter(known, http)


async def screen(settings: Settings, files: dict[str, Any] = FILES, **options: Any) -> Any:
    return await call_adapter(
        adapter(settings, files, []), "companies.by_revenue", {"year": 2025, **options}
    )


async def test_the_total_counts_and_a_subsidiary_joins_its_parent(settings: Settings) -> None:
    found = await screen(settings, min_revenue_usd=2_000_000_000)
    assert found.data["total"] == 1
    row = found.data["companies"][0]
    assert (row["company"], row["revenue_usd"]) == ("BIRCH MILLS INC", 2_500_000_000)
    assert row["tickers"] == ["BRCH", "BRCHP"]
    assert row["same_figure_reported_by"] == ["BIRCH MILLS OPERATING LLC (CIK 0000000010)"]
    assert (row["period_start"], row["period_end"]) == ("2025-01-01", "2025-12-31")
    assert row["label"] == REVENUES
    assert row["filing_url"].endswith("/data/11/000000000126000011/0000000001-26-000011-index.htm")
    assert "1 rows could not be read" in found.data["note"]
    assert found.primitives[0].value == 2_500_000_000


async def test_filters_and_paging(settings: Settings) -> None:
    for options, names in (
        ({"max_revenue_usd": 1_000_000_000}, ["OAK FREIGHT CO"]),
        ({"min_revenue_usd": 1, "state": "tx"}, ["OAK FREIGHT CO"]),
        ({"min_revenue_usd": 1, "limit": 1, "offset": 1}, ["OAK FREIGHT CO"]),
        (
            {"min_revenue_usd": 1, "listed_only": False},
            ["PRIVATE BONDS LLC", "BIRCH MILLS INC", "OAK FREIGHT CO"],
        ),
    ):
        found = await screen(settings, **options)
        assert [row["company"] for row in found.data["companies"]] == names, options
    first = await screen(settings, min_revenue_usd=1, limit=1)
    assert first.page.next_cursor == "1"


async def test_a_foreign_reply_or_no_file_is_no_empty_list(settings: Settings) -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await screen(settings, {REVENUES: {"message": "maintenance"}}, min_revenue_usd=1)
    with pytest.raises(UpstreamError, match="not evidence"):
        await screen(settings, {REVENUES: frame(REVENUES, ccp="CY2024")}, min_revenue_usd=1)
    with pytest.raises(ResourceNotFound, match="2025"):
        await screen(settings, {}, min_revenue_usd=1)


async def test_a_range_is_needed(settings: Settings) -> None:
    with pytest.raises(ValidationError, match="Give min_revenue_usd"):
        await screen(settings)
    with pytest.raises(ValidationError, match="above"):
        await screen(settings, min_revenue_usd=5, max_revenue_usd=1)
