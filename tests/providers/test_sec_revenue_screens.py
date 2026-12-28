"""Public companies by revenue, from invented SEC frames files."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from old_calls import call
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import (
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
    UpstreamRejected,
)
from pergamon.http import HttpGateway
from pergamon.providers.sec_revenue_screens import SecRevenueScreensAdapter

CONTRACTS = "RevenueFromContractWithCustomerExcludingAssessedTax"
WITH_TAXES = "RevenueFromContractWithCustomerIncludingAssessedTax"
TOTAL = "Revenues"
OLD = "SalesRevenueNet"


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
    str(at): {"cik_str": cik, "ticker": ticker, "title": title}
    for at, (cik, ticker, title) in enumerate(
        [
            (11, "BRCH", "Birch Mills Inc"),
            (11, "BRCHP", "Birch Mills Inc"),
            (13, "OAKF", "Oak Freight Co"),
            (14, "ELMF", "Elm Foods Corp"),
            (16, "MAPL", "Maple Stores Inc"),
            (17, "FIRB", "Fir Brewing Co"),
            (18, "ASHM", "Ash Marine Ltd"),
            (19, "PINE", "Pine Tools Inc"),
        ]
    )
}
FILES = {
    CONTRACTS: frame(
        CONTRACTS,
        # Only a part of what the company sells is under contracts.
        fact(11, "BIRCH MILLS INC", 2_100_000_000),
        fact(10, "BIRCH MILLS OPERATING LLC", 2_500_000_000, loc="US-DE"),
        fact(13, "OAK FREIGHT CO", 900_000_000, loc="US-TX"),
        # A company that moved its year end reports a short period.
        fact(14, "ELM FOODS CORP", 5_000_000_000, start="2025-06-01"),
        fact(15, "UNREADABLE CO", None),
        # A shop's fiscal year ends in January.
        fact(16, "MAPLE STORES INC", 700_000_000, start="2025-02-02", end="2026-01-31"),
        fact(17, "FIR BREWING CO", 400_000_000, start="2024-09-29", end="2025-09-27"),
        fact(18, "ASH MARINE LTD", 300_000_000, loc="BM"),
        # The year before it moved its year end stands under one label, the next under the other.
        fact(19, "PINE TOOLS INC", 200_000_000, start="2024-10-01", end="2025-09-30"),
    ),
    TOTAL: frame(
        TOTAL,
        fact(11, "BIRCH MILLS INC", 2_500_000_000),
        fact(12, "PRIVATE BONDS LLC", 3_000_000_000),
        fact(19, "PINE TOOLS INC", 150_000_000),
    ),
    WITH_TAXES: frame(
        WITH_TAXES,
        fact(17, "FIR BREWING CO", 480_000_000, start="2024-09-29", end="2025-09-27"),
    ),
}


class Publisher:
    """Answers with invented files and keeps what was asked."""

    def __init__(self, files: dict[str, Any], status: int = 200) -> None:
        self.files, self.status = files, status
        self.asked: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        if self.status != 200:
            return httpx.Response(self.status, text="Refused")
        if request.url.path.endswith("company_tickers.json"):
            return httpx.Response(200, json=TICKERS)
        found = self.files.get(request.url.path.split("/")[-3])
        return httpx.Response(200, json=found) if found else httpx.Response(404)


def adapter(settings: Settings, publisher: Publisher) -> SecRevenueScreensAdapter:
    known = settings.model_copy(update={"contact_email": "contact@example.com"})
    http = HttpGateway(known, transport=httpx.MockTransport(publisher), resolve_dns=False)
    return SecRevenueScreensAdapter(known, http)


async def screen(settings: Settings, files: dict[str, Any] = FILES, **options: Any) -> Any:
    source = adapter(settings, Publisher(files))
    return await call_adapter(source, "companies.search", {"year": 2025, **options})


async def one(settings: Settings, name: str, **options: Any) -> Any:
    (row,) = (await screen(settings, company_name=name, **options)).data["companies"]
    return row


async def test_the_total_counts_and_a_subsidiary_joins_its_parent(settings: Settings) -> None:
    found = await screen(settings, min_revenue=2_000_000_000)
    (row,) = found.data["companies"]
    assert (row["company_name"], row["revenue_usd"]) == ("BIRCH MILLS INC", 2_500_000_000)
    assert (row["rank"], row["cik"], row["ticker"]) == (1, "0000000011", "BRCH")
    assert row["tickers"] == ["BRCH", "BRCHP"] and row["state"] == "OH"
    assert row["xbrl_tag"] == TOTAL
    assert row["other_figures"] == [{"xbrl_tag": CONTRACTS, "revenue_usd": 2_100_000_000}]
    assert row["same_figure_reported_by"] == ["BIRCH MILLS OPERATING LLC (CIK 0000000010)"]
    assert (row["period_start"], row["period_end"]) == ("2025-01-01", "2025-12-31")
    assert row["filing_url"].endswith("/data/11/000000000126000011/0000000001-26-000011-index.htm")
    # The bond issuer is not lost in silence, and the subsidiary is not counted again.
    assert found.data["left_out_without_ticker"] == 1
    assert "1 more fit but have no ticker" in found.data["note"]
    assert "1 rows could not be read" in found.data["note"]
    assert found.primitives[0].identifiers == {"cik": "0000000011", "ticker": "BRCH"}
    assert "2025-12-31" in found.primitives[0].summary


async def test_fiscal_years_and_labels(settings: Settings) -> None:
    shop = await one(settings, "Maple Stores")
    assert (shop["year"], shop["period_end"]) == (2025, "2026-01-31")
    brewer = await one(settings, "FIRB")
    # Excise taxes are no revenue of the brewer.
    assert (brewer["revenue_usd"], brewer["period_end"]) == (400_000_000, "2025-09-27")
    assert brewer["other_figures"] == [{"xbrl_tag": WITH_TAXES, "revenue_usd": 480_000_000}]
    # The latest fiscal year counts, although the one before it was larger.
    moved = await one(settings, "Pine Tools")
    assert (moved["revenue_usd"], moved["period_end"]) == (150_000_000, "2025-12-31")
    assert "other_figures" not in moved


async def test_sales_with_taxes_count_when_nothing_else_is_reported(settings: Settings) -> None:
    files = {WITH_TAXES: FILES[WITH_TAXES]}
    assert (await one_of(settings, files))["revenue_usd"] == 480_000_000
    old = {OLD: frame(OLD, fact(17, "FIR BREWING CO", 5_000_000))}
    assert (await one_of(settings, old))["xbrl_tag"] == OLD


async def one_of(settings: Settings, files: dict[str, Any]) -> Any:
    (row,) = (await screen(settings, files)).data["companies"]
    return row


async def test_a_part_of_a_year_is_never_shown_as_a_year(settings: Settings) -> None:
    found = await screen(settings, company_name="Elm Foods")
    assert found.data["companies"] == [] and found.data["companies_with_part_of_a_year"] == 1
    assert "Only a part of a year is on file for ELM FOODS CORP" in found.data["note"]
    assert "Only a part of a year" in (await screen(settings, company_name="14")).data["note"]


@pytest.mark.parametrize(
    ("options", "names"),
    [
        ({"max_revenue": 200_000_000}, ["PINE TOOLS INC"]),
        ({"state": "tx"}, ["OAK FREIGHT CO"]),
        ({"state": "Texas"}, ["OAK FREIGHT CO"]),
        ({"limit": 1, "offset": 1}, ["OAK FREIGHT CO"]),
        ({"limit": 1, "sort": "revenue_asc"}, ["PINE TOOLS INC"]),
        ({"limit": 2, "sort": "name"}, ["ASH MARINE LTD", "BIRCH MILLS INC"]),
        ({"min_revenue": 2_600_000_000, "listed_only": False}, ["PRIVATE BONDS LLC"]),
        # A name finds companies without a ticker too, and each company under its own name.
        ({"company_name": "private bonds"}, ["PRIVATE BONDS LLC"]),
        ({"company_name": "Birch Mills Operating"}, ["BIRCH MILLS OPERATING LLC"]),
        ({"company_name": "Birch Mills"}, ["BIRCH MILLS INC"]),
        ({"company_name": "0000000013"}, ["OAK FREIGHT CO"]),
        ({"company_name": "reight"}, ["OAK FREIGHT CO"]),
        ({"state": "DE", "listed_only": False}, ["BIRCH MILLS OPERATING LLC"]),
        ({"state": "DE"}, []),
    ],
)
async def test_filters_order_and_paging(
    settings: Settings, options: dict[str, Any], names: list[str]
) -> None:
    found = (await screen(settings, **options)).data
    assert [row["company_name"] for row in found["companies"]] == names


async def test_a_foreign_company_has_a_place_and_no_state(settings: Settings) -> None:
    row = await one(settings, "ASHM")
    assert row["location"] == "BM" and "state" not in row


async def test_pages_and_one_read_a_day(settings: Settings) -> None:
    publisher = Publisher(FILES)
    source = adapter(settings, publisher)
    first = await call_adapter(source, "companies.search", {"year": 2025, "limit": 1})
    assert first.page is not None and (first.page.next_cursor, first.page.total) == ("1", 6)
    asked = len(publisher.asked)
    assert asked == 5  # Four labels and the tickers.
    await call_adapter(source, "companies.search", {"year": 2025, "state": "OH"})
    assert len(publisher.asked) == asked
    assert {one.headers["user-agent"].split()[-1] for one in publisher.asked} == {
        "contact@example.com"
    }


async def test_a_foreign_reply_or_no_file_is_no_empty_list(settings: Settings) -> None:
    for reply in ({"message": "maintenance"}, frame(TOTAL, ccp="CY2024"), frame(TOTAL, uom="EUR")):
        with pytest.raises(UpstreamError, match="not evidence"):
            await screen(settings, {TOTAL: reply})
    with pytest.raises(ResourceNotFound, match="2025"):
        await screen(settings, {})


async def test_a_refusal_stops_the_other_files(settings: Settings) -> None:
    publisher = Publisher(FILES, status=403)
    with pytest.raises(UpstreamRejected, match="PERGAMON_CONTACT_EMAIL"):
        await call_adapter(adapter(settings, publisher), "companies.search", {})
    assert len(publisher.asked) == 1


async def test_the_sec_wants_a_contact(settings: Settings) -> None:
    http = HttpGateway(settings, transport=httpx.MockTransport(Publisher(FILES)), resolve_dns=False)
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_CONTACT_EMAIL"):
        await call_adapter(SecRevenueScreensAdapter(settings, http), "companies.search", {})


@pytest.mark.parametrize(
    "options", [{"min_revenue": 5, "max_revenue": 1}, {"state": "ZZ"}, {"year": 1999}]
)
async def test_unclear_questions_are_refused(settings: Settings, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await screen(settings, **options)


async def test_pin_a_year_that_was_not_asked_is_named(settings: Settings) -> None:
    result = await screen(settings, year=None)
    assert "No year was asked" in result.data["note"]
    result = await screen(settings, year=2025)
    assert "No year was asked" not in result.data["note"]


async def test_pin_the_old_revenue_operation(settings: Settings) -> None:
    known = settings.model_copy(update={"contact_email": "contact@example.com"})
    found = await call(
        known,
        Publisher(FILES),
        "sec:companies.by_revenue",
        year=2025,
        min_revenue_usd=1_000_000_000,
    )
    (row,) = found.data["companies"]
    assert (row["revenue_usd"], row["tickers"]) == (2_500_000_000, ["BRCH", "BRCHP"])
    assert row["place"] and row["label"] == TOTAL and row["company"]
    assert found.data["left_out_without_ticker"] == 1
    (item,) = found.primitives
    assert (item.id, item.provider) == ("sec:revenue:0000000011:2025-12-31", "sec")
