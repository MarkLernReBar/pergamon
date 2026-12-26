"""Funding rounds and acquisitions from announcements and the FTC, with invented companies."""

from __future__ import annotations

from datetime import date, timedelta
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.contracts import AdapterResult
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.deal_headlines import Purchase, read_purchase
from pergamon.providers.private_deals import (
    PrivateDeals,
    acquisition_facts,
    funding_facts,
    is_round,
)

WINDOW = {"since": "2026-01-01", "until": "2026-12-20"}


def card(day: str, title: str, lead: str = "") -> str:
    slug = title.casefold().replace(" ", "-")
    return (
        f'<div class="row newsCards"><a href="/news-releases/{slug}.html"><h3><small>{day}</small> '
        f"{title}</h3><p>{lead}</p></a></div>"
    )


async def ask(
    settings: Settings, handler: Any, capability: str = "announcements.search", **options: Any
) -> AdapterResult:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(PrivateDeals(http), capability, {**WINDOW, **options})
    finally:
        await http.close()


@pytest.mark.parametrize(
    ("title", "fits"),
    [
        ("Birch Robotics Raises $40 Million CAD Series B to Build Arms", True),
        ("BIRCH CLOSES SERIES B TO GROW", True),
        ("Birch Emerges From Stealth With $41 Million Seed to Build Arms", True),
        ("Birch Closes $8 Million Funding Round to Scale", True),
        ("Birch Capital Raises $4 Billion for Oversubscribed Fund VII", False),
        ("Birch Announces Funding of $200 Million Term Loan", False),
        ("Birch Plans up to $33 Million Series D Preferred Stock Offering", False),
        ("Birch Market worth $10.8 billion by 2031", False),
    ],
)
def test_which_headlines_tell_of_a_round(title: str, fits: bool) -> None:
    assert is_round(title) is fits


def test_facts_of_a_round() -> None:
    title = "Birch Robotics Raises $19.5 Million at $3.5 Billion Valuation to Build Arms"
    facts = funding_facts(
        title, "The Series A was led by Elm Ventures and Oak Capital, with others."
    )
    assert facts == {
        "company": "Birch Robotics",
        "amount": "$19.5 Million",
        "amount_usd": 19_500_000,
        "round": "Series A",
        "led_by": "Elm Ventures and Oak Capital",
        "not_in_headline": ["round", "led_by"],
    }
    canada = funding_facts("Birch Raises $40 Million CAD Series B Led by Elm to Grow", "")
    assert (canada["amount_usd"], canada["led_by"]) == (None, "Elm")
    assert "not_in_headline" not in canada
    assert funding_facts("Birch announces funding round at $5.1B valuation", "")["amount"] is None


@pytest.mark.parametrize(
    ("title", "buyer", "bought"),
    [
        ("Birch Acquires Oak Foods, Expanding in Ohio", "Birch", "Oak Foods"),
        ("Birch to Acquire Oak Foods", "Birch", "Oak Foods"),
        ("Birch Announces Agreement to Acquire Oak Foods", "Birch", "Oak Foods"),
        ("Birch (NYSE: BRC) Completes All-Cash Acquisition of Oak", "Birch", "Oak"),
        ("Birch Expands Ohio Footprint with Acquisition of Oak Foods", "Birch", "Oak Foods"),
        ("Oak Foods to be acquired by Birch for $11 a share", "Birch", "Oak Foods"),
        ("Oak Foods to be acquired by Birch for $11.00 per common unit", "Birch", "Oak Foods"),
        ("Birch Completes Oak Foods Acquisition", "Birch", "Oak Foods"),
        ("Birch Speeds Up and Expands Ohio Reach With Oak/ABC Acquisition", "Birch", "Oak/ABC"),
        ("Elm Advisory Announces the Acquisition of Oak Foods by Birch Inc.", "Birch Inc.", "Oak"),
        ("Birch Acquires Oak's U.S. Foods Business and Becomes Birchwood", "Birch", "Oak's U.S."),
        ("Birch Acquires Oak Heating, Air & Plumbing in Ohio", "Birch", "Oak Heating, Air"),
        ("Birch, an Elm Portfolio Company, Acquires Oak Foods", "Birch", "Oak Foods"),
        ("birchy acquires Oak Foods to grow", "birchy", "Oak Foods"),
        ("Oak Foods Begins Next Chapter Following Acquisition by Birch", "Birch", "Oak Foods"),
        ("Birch Acquires Oak Insurance to Grow in Property & Casualty Lines", "Birch", "Oak"),
        ("Birch Acquires Oak Foods to Meet the Advisor Market's Demand", "Birch", "Oak Foods"),
    ],
)
def test_sides_of_an_acquisition(title: str, buyer: str, bought: str) -> None:
    deal = read_purchase(title)
    assert isinstance(deal, Purchase)
    assert deal.buyer == buyer or buyer == "Birch" and str(deal.buyer).startswith("Birch")
    assert str(deal.bought).startswith(bought)


def test_share_seller_and_merger() -> None:
    share = read_purchase("Birch Completes Acquisition of Controlling Interest in Oak Foods")
    assert share == Purchase("Birch", "Oak Foods", "completed", share="Controlling Interest")
    sold = read_purchase("Elm Partners to Sell Oak Foods to Birch for $2 Billion")
    assert sold == Purchase("Birch", "Oak Foods", "agreed", seller="Elm Partners")
    joined = read_purchase("Oak Foods and Elm Dairy Merge to Form Birch")
    assert joined == Purchase(None, None, "announced", merging=("Oak Foods", "Elm Dairy"))
    assert read_purchase("Oak and Elm Complete Merger, Creating a Leader") == Purchase(
        None, None, "completed", merging=("Oak", "Elm")
    )


def test_first_lines_name_what_the_headline_leaves_out() -> None:
    deal = read_purchase(
        "Birch strengthens its dairy business through acquisition in India",
        "Birch has completed the acquisition of Oak Foods, an India-based maker of cheese.",
    )
    assert deal == Purchase("Birch", "Oak Foods", "announced", from_first_lines=True)
    kept = read_purchase("Birch Acquires Oak to Table, Growing", "Birch acquired Oak to Table, a")
    assert isinstance(kept, Purchase) and kept.bought == "Oak to Table"


@pytest.mark.parametrize(
    ("title", "why"),
    [
        ("Birch Announces Expected Closing Date of Merger with Oak", "news_about_a_deal"),
        ("Oak Stockholders Approve Acquisition by Birch", "news_about_a_deal"),
        ("Birch Declares Dividend in Connection with Merger with Oak", "news_about_a_deal"),
        ("Birch Launches Tender Offer to Acquire Its Outstanding Shares", "news_about_a_deal"),
        ("Birch Announces Proposal to Acquire Oak", "news_about_a_deal"),
        ("Elm Law Represents Oak in Its Acquisition by Birch", "adviser_or_law_firm"),
        ("SHAREHOLDER ALERT: Elm Law Investigates Merger of Birch", "adviser_or_law_firm"),
        ("Birch Acquires 55-Acre Industrial Park in Ohio", "property_or_rights"),
        ("Birch Acquires Former Oak Facility in Ohio", "property_or_rights"),
        ("Birch Real Estate Acquires Oak Terrace in Ohio", "property_or_rights"),
        ("Birch Acquires Oak Square, a Grocery-Anchored Center", "property_or_rights"),
        ("Birch Completes 115th Acquisition", "no_buyer_or_company_named"),
        ("Birch Completes Oklahoma Acquisition", "no_buyer_or_company_named"),
        ("Birch Completes the Sale of Oak Foods", "no_buyer_or_company_named"),
        ("Birch Will Not Acquire Oak", "news_about_a_deal"),
        ("Birch Denies Plans to Acquire Oak", "news_about_a_deal"),
        ("Birch Buys Back $2 Billion of Stock", "news_about_a_deal"),
        ("Jo Doe Calls for Sale of Company to Maximize Value", "news_about_a_deal"),
        ("Birch and Oak Announce Receipt of Approvals for Acquisition of Oak", "news_about_a_deal"),
        ("Birch Acquires 1,200 Bitcoin", "property_or_rights"),
        ("Birch Acquires Bitcoin Worth $50 Million", "property_or_rights"),
        ("Birch Acquires Two New Aircraft", "property_or_rights"),
        ("Birch Acquires an Alton Office Tower for $17 Million", "property_or_rights"),
        ("Birch Acquires 33 Copper and Zinc Projects in Utah", "property_or_rights"),
        ("Birch Equities Acquires Oak Terrace and Plans Renovation", "property_or_rights"),
        ("How Birch Acquired Oak Foods", "no_buyer_or_company_named"),
        ("Oak to Sell Controlling Stake to Birch", "no_buyer_or_company_named"),
        ("40% of Firms Plan to Acquire Software Makers", "no_buyer_or_company_named"),
        ("Birch Acquires $900 Million Firm", "no_buyer_or_company_named"),
        ("Birch Announces Sale of Oakmab for Up to $2 Billion", "no_buyer_or_company_named"),
        ("Birch Announces Future Board Following Oak Acquisition", "no_buyer_or_company_named"),
    ],
)
def test_what_is_no_purchase_of_a_company(title: str, why: str) -> None:
    assert read_purchase(title) == why


@pytest.mark.parametrize(
    ("title", "sides"),
    [
        ("Birch Acquires Equity Homes", ("Birch", "Equity Homes", None)),
        ("Birch Acquires Full Sail Foods", ("Birch", "Full Sail Foods", None)),
        ("Birch Acquires Minority Stake in Oak", ("Birch", "Oak", "Minority Stake")),
        ("Birch to Acquire up to 49.9% in Oak", ("Birch", "Oak", "up to 49.9%")),
        (
            "Birch to Acquire All Shares in Oak Group of Ohio",
            ("Birch", "Oak Group of Ohio", "All Shares"),
        ),
        ("Birch to Acquire Strategic Assets of Oak AI", ("Birch", "Oak AI", "assets")),
        ("Birch Enters Joint Venture with Elm to Acquire Oak", ("Birch", "Oak", None)),
        ("Birch Partners with Management to Acquire Oak", ("Birch", "Oak", None)),
        ("Birch Forms & Labels Acquires Oak", ("Birch Forms & Labels", "Oak", None)),
        (
            "Birch Acquires Hill to Hill Paving, Adding Crews",
            ("Birch", "Hill to Hill Paving", None),
        ),
        ("Oak Announces Completion of Acquisition by Birch", ("Birch", "Oak", None)),
        ("Elm Grows; Oak Acquired by Birch", ("Birch", "Oak", None)),
    ],
)
def test_the_two_names_stand_alone(title: str, sides: tuple[str, str, str | None]) -> None:
    deal = read_purchase(title)
    assert not isinstance(deal, str)
    assert (deal.buyer, deal.bought, deal.share) == sides


def test_an_adviser_is_no_seller() -> None:
    deal = read_purchase("Elm Investment Banking Closes Sale of Oak to Birch")
    assert not isinstance(deal, str)
    assert (deal.buyer, deal.bought, deal.seller) == ("Birch", "Oak", None)


def test_a_very_long_headline_is_read_quickly() -> None:
    started = monotonic()
    read_purchase("A " * 50_000 + "acquisition")
    assert monotonic() - started < 5


def test_an_amount_that_tells_the_size_is_not_a_price() -> None:
    paid: Any = acquisition_facts("Birch to Acquire Oak Foods for $1.2 Billion", "")
    assert paid["amount_usd"] == 1_200_000_000
    sized: Any = acquisition_facts("Birch Acquires Oak, a Firm with over $345 Million in AUM", "")
    assert sized["bought"] == "Oak" and sized["amount"] is None


async def test_left_out_headlines_are_counted(settings: Settings) -> None:
    rows = [
        card("Dec 10, 2026, 09:00 ET", "Birch Acquires Oak Foods"),
        card("Dec 10, 2026, 09:00 ET", "Elm Advises Ash on Its Acquisition by Yew"),
        card("Dec 10, 2026, 09:00 ET", "Elm Opens an Office"),
        card("Nov 10, 2025, 09:00 ET", "Elm Advises Yew on Its Acquisition by Ash"),
    ]
    result = await ask(
        settings, lambda _: httpx.Response(200, html="".join(rows)), deal="acquisition"
    )
    data: Any = result.data
    assert [row["bought"] for row in data["deals"]] == ["Oak Foods"]
    assert data["left_out"] == {"adviser_or_law_firm": 1}
    assert any("1 notices of advisers" in note for note in data["notes"])


async def test_an_older_window_starts_at_its_last_day(settings: Settings) -> None:
    """The lists take a date. A search takes none, so its pages are halved until the day is met."""
    asked: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params)
        number = int(request.url.params["page"])
        if "keyword" not in request.url.params:
            return httpx.Response(200, html=card("Mar 09, 2026, 09:00 ET", "Birch Acquires Oak"))
        day = date(2026, 12, 20) - timedelta(days=3 * number)
        cards = "".join(
            card(f"{day:%b %d, %Y}, 09:00 ET", f"Birch {number}-{n} Raises $4 Million")
            for n in range(100)
        )
        return httpx.Response(200, html=f'<p data-totallist="9950"></p>{cards}')

    listed: Any = (await ask(settings, handler, deal="acquisition", until="2026-03-09")).data
    assert [row["announced"] for row in listed["deals"]] == ["2026-03-09"]
    assert (asked[0]["month"], asked[0]["day"], asked[0]["year"]) == ("03", "10", "2026")
    asked.clear()
    options = {"words": "dairy", "since": "2026-05-01", "until": "2026-05-31", "limit": 5}
    found: Any = (await ask(settings, handler, **options)).data
    assert {row["announced"] for row in found["deals"]} == {"2026-05-30"}
    assert len(asked) < 12 and found["read_back_to"] == "2026-05-30"


async def test_a_named_company_keeps_only_its_own_headlines(settings: Settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["keyword"])
        rows = [
            card("Dec 10, 2026, 09:00 ET", "Birch Raises $4 Million Series B", "Birch (NYSE: BRC)"),
            card("Dec 10, 2026, 09:00 ET", "Birch Raises $4 Million Series B"),
            card("Nov 02, 2026, 09:00 ET", "Birchwood Raises $9 Million Seed"),
            card("Oct 02, 2026, 09:00 ET", "Birch Opens an Office"),
            card("Oct 02, 2025, 09:00 ET", "Birch Raises $1 Million Seed"),
        ]
        return httpx.Response(200, html="".join(rows))

    result = await ask(settings, handler, company="Birch")
    data: Any = result.data
    assert asked == ['"Birch"']
    (row,) = data["deals"]
    assert (row["announced"], row["amount_usd"], row["round"]) == (
        "2026-12-10",
        4_000_000,
        "Series B",
    )
    assert row["names_a_listed_company"] and row["link"].startswith("https://www.prnewswire.com/")
    assert result.page is not None and result.page.total == 1


async def test_pages_are_read_until_the_first_day_or_the_bound(settings: Settings) -> None:
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params["page"])
        day = f"Dec {20 - int(pages[-1]):02d}, 2026, 09:00 ET"
        titles = (f"Birch {pages[-1]}-{n} Raises $4 Million" for n in range(100))
        return httpx.Response(200, html="".join(card(day, title) for title in titles))

    data: Any = (await ask(settings, handler, words="robotics", limit=5)).data
    assert pages == ["1"] and (data["count"], data["found"]) == (5, 100)
    assert data["read_back_to"] == "2026-12-19"
    pages.clear()
    await ask(settings, handler, words="robotics", since="2026-12-18", limit=200)
    assert pages == ["1", "2"]


async def test_no_result_is_an_answer_and_another_page_is_not(settings: Settings) -> None:
    empty = await ask(
        settings, lambda _: httpx.Response(200, html="<b>No Results Found</b>"), company="Birch"
    )
    data: Any = empty.data
    assert data["deals"] == [] and "sec-form-d" in " ".join(data["notes"])
    for page in ("<p>Please wait</p>", '<div class="newsCards"><h3>Birch</h3></div>'):
        with pytest.raises(UpstreamError):
            await ask(settings, lambda _, page=page: httpx.Response(200, html=page), words="x y")


async def test_clearances_ask_for_either_side_and_page(settings: Settings) -> None:
    asked: list[dict[str, list[str]]] = []

    def notice(**facts: Any) -> dict[str, Any]:
        known = {
            "acquiring-party": "Birch Fund II",
            "acquired-party": "Oak Holdings",
            "acquired-entities": ["Oak Foods LLC"],
            "date": "2026-12-03",
            "transaction-number": "20270001",
        }
        return {"attributes": known | facts}

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(parse_qs(urlsplit(str(request.url)).query))
        return httpx.Response(200, json={"data": [notice()], "meta": {"count": 3}})

    result = await ask(settings, handler, "clearances.search", company="Oak Foods", limit=1)
    data: Any = result.data
    assert data["clearances"][0]["bought"] == ["Oak Foods LLC"] and data["total"] == 3
    assert result.page is not None and result.page.next_cursor == "1"
    (query,) = asked
    assert query["filter[entities][condition][value]"] == ["Oak Foods"]
    assert query["filter[since][condition][value]"] == ["2026-01-01"]
    assert "api_key" not in " ".join(str(url) for url in result.source_urls)
    for body in ({"data": []}, {"data": [notice(date="soon")], "meta": {"count": 1}}):
        with pytest.raises(UpstreamError):
            await ask(settings, lambda _, b=body: httpx.Response(200, json=b), "clearances.search")


async def test_days_in_the_wrong_order_are_refused(settings: Settings) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, lambda _: httpx.Response(200), since=date(2026, 12, 21).isoformat())
