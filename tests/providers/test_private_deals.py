"""Funding rounds and acquisitions from announcements and the FTC, with invented companies."""

from __future__ import annotations

from datetime import date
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
from pergamon.providers.private_deals import (
    PrivateDeals,
    acquisition_facts,
    funding_facts,
    is_deal,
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
    ("title", "deal", "fits"),
    [
        ("Birch Robotics Raises $40 Million CAD Series B to Build Arms", "funding", True),
        ("BIRCH CLOSES SERIES B TO GROW", "funding", True),
        ("Birch Emerges From Stealth With $41 Million Seed to Build Arms", "funding", True),
        ("Birch Closes $8 Million Funding Round to Scale", "funding", True),
        ("Birch Capital Raises $4 Billion for Oversubscribed Fund VII", "funding", False),
        ("Birch Announces Funding of $200 Million Term Loan", "funding", False),
        ("Birch Plans up to $33 Million Series D Preferred Stock Offering", "funding", False),
        ("Birch Market worth $10.8 billion by 2031", "funding", False),
        ("Birch Acquires Oak Foods", "acquisition", True),
        ("Birch Acquires 55-Acre Industrial Park in Ohio", "acquisition", False),
        ("SHAREHOLDER ALERT: Lawyers look at the Merger of Birch", "acquisition", False),
    ],
)
def test_which_headlines_tell_of_a_deal(title: str, deal: Any, fits: bool) -> None:
    assert is_deal(title, deal) is fits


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
        ("Oak and Elm Complete Their Merger", None, None),
    ],
)
def test_sides_of_an_acquisition(title: str, buyer: str | None, bought: str | None) -> None:
    facts = acquisition_facts(title)
    assert (facts["buyer"], facts["bought"]) == (buyer, bought)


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
    assert pages == ["1", "2", "3"] and (data["count"], data["found"]) == (5, 300)
    assert any("back to 2026-12-17" in note for note in data["notes"])
    pages.clear()
    await ask(settings, handler, words="robotics", since="2026-12-19")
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
