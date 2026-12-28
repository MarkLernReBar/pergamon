"""X3, X4 and X8: a sentence on a company's site gives its number only what it says about it.

A date, a holder or a scope of one clause never passes to the number of another. Every test runs
the real adapter through the gateway. The websites are made up.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import company_sites
from pergamon.registry import ProviderRegistry

Row = dict[str, Any]
FILLER = "<p>Read on to learn how a visit is planned and what happens after the first call.</p>" * 6


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)


def _facts(record: Any) -> Row:
    facts: Row = record.model_dump().get("dimensions") or {}
    return facts


async def _site(settings: Settings, *lines: str) -> tuple[Row, list[Any]]:
    """The answer about a site of one page with these lines, and its records."""
    text = "".join(f"<p>{line}</p>" for line in lines)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/":
            return httpx.Response(404, html="<h1>Not found</h1>")
        return httpx.Response(
            200,
            html=f"<html><head><title>Example Company</title></head><body><main>{text}{FILLER}"
            "</main></body></html>",
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    registry = ProviderRegistry([*company_sites.build_adapters(settings, http)])
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    request = ExecuteRequest(
        provider="company-site",
        capability="claims.read",
        options={"domain": "example-company.com"},
    )
    try:
        full = await gateway.execute(request, request_id="t")
    finally:
        await http.close()
    assert isinstance(full.data, dict)
    return full.data, [row for row in full.primitives if "status" in _facts(row)]


async def _number(settings: Settings, line: str, number: int) -> Row:
    data, _ = await _site(settings, line)
    rows = [row for row in data["claims"] if number in (row["low"], row["high"])]
    assert rows, line
    return rows[0]


@pytest.mark.parametrize(
    ("line", "number"),
    [
        ("As of 2015 we had 12 trucks, and now we have 28 trucks.", 28),
        ("As of 2020 we had 8 locations but today we have 14 locations.", 14),
        ("As of December 2019 we had 30 employees; now we have 45 employees.", 45),
        ("As of June 2020 we are ISO certified, and we now run 28 trucks.", 28),
        ("As of 2024, we operate 28 trucks, and today we employ 45 people.", 45),
        ("As of 2022, smoking is banned, and our team now has 45 employees.", 45),
        ("As of 2019 we stopped selling parts and operate 28 trucks.", 28),
        ("As of 2023 our prices rose, but Example Company runs 28 trucks.", 28),
        ("As of 2020 we have been ISO certified while running 28 trucks.", 28),
        ("As of 2024 we manage 900 homes, up from 600 homes in 2020.", 600),
        ("We have 28 trucks, all certified as of June 2020.", 28),
        ("We had 12 trucks, as of 2024 we have 28 trucks.", 12),
        # Something else stands between the date and the number.
        ("As of 2024 the law requires permits, so all of our 28 trucks have one.", 28),
        ("As of 2015 we have been family owned, with 28 trucks.", 28),
        ("As of 2020 carbon neutral, our company runs 28 trucks.", 28),
        ("As of 2015 a family business, we operate 28 trucks.", 28),
        ("As of 2018 we have a new owner and 45 employees.", 45),
        ("As of 2015 we had 12 trucks, growing to 28 trucks this year.", 28),
        ("We have 28 trucks in compliance as of 2021.", 28),
        ("We have 28 trucks meeting the noise rule as of 2021.", 28),
        # Too far from the plain forms to be sure of
        ("As of 2024, our company, based in Dayton, has 28 trucks.", 28),
        ("As of 2024, we own 12 trucks and lease 28 trucks.", 28),
        ("As of 2024, we operate 28 trucks, 5 shops and 45 employees.", 45),
    ],
)
async def test_x4_a_date_of_one_clause_never_passes_to_the_number_of_another(
    settings: Settings, line: str, number: int
) -> None:
    assert (await _number(settings, line, number))["as_of"] is None


@pytest.mark.parametrize(
    ("line", "number", "day"),
    [
        ("As of 2015 we had 12 trucks, and now we have 28 trucks.", 12, "2015"),
        ("As of 2020 we had 8 locations but today we have 14 locations.", 8, "2020"),
        ("As of 2019 we had 12 trucks; as of 2024 we have 28 trucks.", 28, "2024"),
        ("As of March 31, 2025, Example Company operates 14 locations.", 14, "2025-03-31"),
        ("As of 2024, we own 12 trucks and lease 28 trucks.", 12, "2024"),
        ("As of 2017 we had just 12 trucks.", 12, "2017"),
        ("In 2016 we had 12 trucks.", 12, "2016"),
        ("We employ 45 people worldwide as of March 2026.", 45, "2026-03"),
        ("We employ 45 people (as of March 2026).", 45, "2026-03"),
        ("We employ 45 people in New Jersey as of March 2026.", 45, "2026-03"),
    ],
)
async def test_x4_a_date_stays_with_the_number_of_its_own_clause(
    settings: Settings, line: str, number: int, day: str
) -> None:
    assert (await _number(settings, line, number))["as_of"] == day


async def test_x4_the_record_has_no_day_of_an_older_number(settings: Settings) -> None:
    line = "As of 2015 we had 12 trucks, and now we have 28 trucks."
    data, records = await _site(settings, line, "We operate 40 trucks.")
    now = next(_facts(row) for row in records if _facts(row).get("low") == 28)
    assert not now.get("as_of")
    assert [split["dates_differ"] for split in data["disagreements"]] == [False]


@pytest.mark.parametrize(
    ("line", "relation"),
    [
        # Two kinds are joined, and the page does not say how many there are of each.
        ("Our fleet of 28 owned and leased trucks covers Ohio.", "owned and leased"),
        ("We have 28 leased and owned trucks.", "owned and leased"),
        ("We run 28 company-owned and leased trucks.", "owned and leased"),
        ("We run 28 company-owned and owner-operator trucks.", None),
        ("We run 28 franchised and company-owned trucks.", None),
        ("We run 28 trucks, owned and rented.", None),
        ("We rent and own 28 trucks.", None),
        ("We own 28 trucks, some of them leased.", None),
        ("We own 28 trucks jointly with a neighbor.", None),
        # Not all of them
        ("We own nearly all of our 28 trucks.", None),
        ("We own almost all of our 28 trucks.", None),
        ("We own virtually all of our 28 trucks.", None),
        ("We own just about all of our 28 trucks.", None),
        ("We mostly own 28 trucks.", None),
        ("Most of our 28 trucks are company-owned.", None),
        ("Half of our 28 trucks are owned.", None),
        ("Only 6 of our 28 trucks are owned.", None),
        ("Nearly all of our 28 trucks are owned.", None),
        ("None of our 28 trucks is owned; all are leased.", None),
        ("Most of our 28 trucks are leased.", None),
        ("We run 28 trucks, all but three company-owned.", None),
        # A part of them is held in another way, or somebody else holds them too.
        ("We own 28 trucks, of which 6 are leased.", None),
        ("We own 28 trucks, 22 owned outright and 6 leased.", None),
        ("We own 28 trucks (6 leased).", None),
        ("We own 28 trucks; 6 are leased.", None),
        ("We own 28 trucks with our partner, Acorn.", None),
        ("We own 28 trucks through a joint venture.", None),
        ("We own 28 trucks except for two on loan.", None),
        ("We own 28 trucks less four that belong to a bank.", None),
        ("We run 28 company-owned, driver-owned trucks.", None),
        # Another word about owning or leasing leaves it open.
        ("We own 28 trucks and rent out our yard.", None),
        ("We run 28 company-owned trucks and 14 leased trailers.", None),
        # All of them
        ("We own all of our 28 trucks.", "owned"),
        ("We own 28 trucks and serve all of Ohio.", "owned"),
        ("We own at least 28 trucks.", "owned"),
        ("We own 28 trucks and lease 6 trucks.", "owned"),
        ("We lease 6 trucks and own 28 trucks.", "owned"),
        ("We own 6 trucks and lease 28 trucks.", "leased"),
        ("We own and lease 6 trucks and lease 28 trucks.", None),
        ("We lease 6 trucks and own and lease 28 trucks.", None),
        ("We own 6 trucks and own and lease 28 trucks.", None),
        ("We own and manage 6 trucks and lease 28 trucks.", None),
        ("We own 28 trucks and lease 6 of them.", None),
        ("We own 28 trucks with our partner and lease 6 trucks.", None),
        ("We own 28 trucks and lease 6 to others.", None),
        ("We run 28 company-owned trucks and 14 trailers.", "owned"),
        ("Our 28 trucks are all company-owned.", "owned"),
        ("Our 28 trucks are owned and leased.", "owned and leased"),
        ("Our company leases more than 28 trucks.", "leased"),
        ("We have 28 owned and operated trucks.", "owned"),
        ("We run 28 trucks, all owned and maintained by us.", "owned"),
    ],
)
async def test_x3_owned_needs_a_number_that_is_owned_whole(
    settings: Settings, line: str, relation: str | None
) -> None:
    row = await _number(settings, line, 28)
    assert (row["status"], row["relation"]) == ("stated", relation)


async def test_x3_managed_homes_of_two_kinds_of_owners_are_managed(settings: Settings) -> None:
    row = await _number(settings, "We manage 900 owned and third-party homes.", 900)
    assert row["relation"] == "managed"


@pytest.mark.parametrize(
    ("line", "number", "status"),
    [
        ("Every driver is certified and we have 28 trucks.", 28, "stated"),
        ("Every member of our team is trained and we employ 45 people.", 45, "stated"),
        ("Each crew is insured and the company has 45 employees.", 45, "stated"),
        ("Each of our drivers is local and our fleet has 28 trucks.", 28, "stated"),
        ("Every delivery counts because Example Company runs 28 trucks.", 28, "stated"),
        ("Every spring our company has 28 trucks ready.", 28, "stated"),
        ("Every Monday our crew runs 28 trucks.", 28, "stated"),
        ("Each of our 6 shops has 8 service bays.", 8, "mentions"),
        ("Each of the 6 shops we run has 8 service bays.", 8, "mentions"),
        ("Every shop is clean and has 8 service bays.", 8, "mentions"),
        ("Each new Example Company shop has 8 service bays.", 8, "mentions"),
        ("Every crew in our company has 4 trucks.", 4, "mentions"),
    ],
)
async def test_x8_each_takes_only_the_number_of_its_own_clause(
    settings: Settings, line: str, number: int, status: str
) -> None:
    assert (await _number(settings, line, number))["status"] == status


@pytest.mark.parametrize(
    "line",
    [
        "We are the largest franchisee of Globex, operating 14 locations.",
        "We are the largest franchisee of Globex with 14 locations in Ohio.",
        "We are a licensee of Globex operating 14 locations in Ohio.",
        "We are a member of the Globex network with 14 locations of our own.",
        "A franchisee of Globex since 1990, we serve Ohio with 14 trucks.",
        "We are a franchisee of Globex that operates 14 locations.",
        "We are a proud member of the National Movers Association with 14 trucks.",
        "Be part of a company with 14 trucks.",
        "The shop is run by a family company with 14 employees.",
    ],
)
async def test_x8_a_franchisee_keeps_its_own_number(settings: Settings, line: str) -> None:
    assert (await _number(settings, line, 14))["status"] == "stated"


@pytest.mark.parametrize(
    "line",
    [
        "We are a franchisee of Globex, which has 640 locations.",
        "We are a franchisee of Globex, a brand with 640 locations.",
        "We are a franchisee of a national brand with 640 locations.",
        "We are part of a group that has 640 locations.",
        "We are owned by Globex Freight, which operates 640 trucks.",
        "Our parent, Globex Freight, has 640 trucks.",
        "Our parent Globex Freight has 640 trucks.",
        "Globex Freight, our parent, has 640 trucks.",
        "Globex Freight, the parent of Example Company, has 640 trucks.",
        "Globex Freight is our parent company and has 640 trucks.",
        "Globex Freight, which owns us, has 640 trucks.",
        "Our corporate parent has 640 trucks.",
        "Our holding company has 640 trucks.",
        "Our parent organization has 640 trucks.",
        "Our sister, Globex Freight, has 640 trucks.",
        "Our affiliate, Globex Freight, has 640 trucks.",
        "Our parent, Globex Freight, bought us in 2019 and has 640 trucks.",
        "Our parent, Globex Freight, serves 640 customers.",
        "Our parent (Globex Freight) has 640 trucks.",
        "Globex Freight (our parent) has 640 trucks.",
        "The fleet of our parent, Globex Freight, has 640 trucks.",
        "Our sister carrier, Globex, has 640 trucks.",
        "Our sister division, Globex, has 640 trucks.",
        "Globex, an affiliate of Example Company, has 640 trucks.",
        "Globex Freight, parent to Example Company, employs 640 people.",
        "Globex, the company that owns us, has 640 trucks.",
        "Globex Freight is a subsidiary of Example Company and has 640 trucks.",
        "Our subsidiaries, all based in Ohio, employ 640 people.",
        "Example Company's subsidiaries employ 640 people.",
    ],
)
async def test_x8_a_number_of_a_parent_sister_or_brand_is_not_the_companys(
    settings: Settings, line: str
) -> None:
    data, records = await _site(settings, line)
    assert [row["status"] for row in data["claims"]] == ["mentions"]
    assert not records


@pytest.mark.parametrize(
    "line",
    [
        "Backed by our parent, Globex Freight, we run 28 trucks.",
        "Backed by our parent, Globex Freight, Example Company runs 28 trucks.",
        "Our parent, Globex Freight, bought us in 2019, and we run 28 trucks.",
        "Our parent company is based in Ohio and our fleet has 28 trucks.",
        "Our parent company Globex helps us keep 28 trucks on the road.",
        "Example Company is the parent of Globex Leasing and has 28 trucks.",
        "Example Company, a subsidiary of Globex, has 28 trucks.",
        "As the parent company, we run 28 trucks.",
        # Who owns or backs the company comes first, and then it speaks of itself.
        "Owned by the Lee family, Example Company is a trucking company that runs 28 trucks.",
        "Owned and operated by the Lee family, we are a moving company that employs 28 people.",
        "As a member of the Ohio Trucking Association, we are a carrier that operates 28 trucks.",
        "Backed by 40 years of experience, we are a company that runs 28 trucks.",
        "Affiliated with Globex Van Lines, we are a moving company that has 28 trucks.",
        "Example Company is run by veterans, a firm that manages 28 homes.",
        "This site is operated by Example Company, a moving company with 28 trucks.",
        "Acorn Leasing is part of Example Company, a group with 28 trucks.",
        # Its subsidiaries are a part of the company.
        "Example Company and its subsidiaries employ 28 people.",
        "Example Company, together with its subsidiaries, employs 28 people.",
        "The company and its subsidiaries operate 28 trucks.",
        "We and our subsidiaries operate 28 locations.",
        "Example Company and its subsidiaries serve 28 customers.",
    ],
)
async def test_x8_a_company_with_a_parent_keeps_its_own_number(
    settings: Settings, line: str
) -> None:
    assert (await _number(settings, line, 28))["status"] == "stated"


async def test_x8_a_certificate_of_the_company_and_its_subsidiaries(settings: Settings) -> None:
    line = "Example Company and its subsidiaries are ISO 9001 certified."
    data, _ = await _site(settings, line)
    assert [row["status"] for row in data["claims"]] == ["certified"]


async def test_x8_the_total_of_a_named_parent_is_no_disagreement(settings: Settings) -> None:
    data, _ = await _site(
        settings, "We operate 14 locations.", "Our parent, Globex Brands, has 230 locations."
    )
    assert data["topics"]["locations"] == "stated"
    assert data["disagreements"] == []


async def test_x8_a_parents_start_and_certificate_are_not_the_companys(settings: Settings) -> None:
    data, records = await _site(
        settings,
        "Our parent, Globex Freight, was founded in 1911.",
        "Our parent, Globex Freight, is ISO 9001 certified.",
    )
    assert {row["status"] for row in data["claims"]} == {"mentions"}
    assert not records


@pytest.mark.parametrize(
    ("line", "number", "status"),
    [
        ("The franchise has 510 locations worldwide; our group owns 11 of them.", 510, "mentions"),
        ("We trained 700 employees for local manufacturers.", 700, "mentions"),
        ("We manage community associations representing 12,000 homes.", 12000, "mentions"),
        # Its own
        ("We trained our 45 employees in first aid.", 45, "stated"),
        ("The brand has 14 locations.", 14, "stated"),
        ("The chain has 14 stores and we own all of them.", 14, "stated"),
        ("We manage homeowners associations and 900 rental homes.", 900, "stated"),
    ],
)
async def test_x8_a_number_of_others_or_of_work_done_is_not_the_companys(
    settings: Settings, line: str, number: int, status: str
) -> None:
    assert (await _number(settings, line, number))["status"] == status


async def test_x8_the_people_who_report_to_one_site_are_a_part(settings: Settings) -> None:
    line = "Between 200 and 250 employees report to our Dayton campus."
    row = await _number(settings, line, 200)
    assert (row["status"], row["scope"]) == ("part", "Dayton campus")


@pytest.mark.parametrize(
    ("line", "number", "scope"),
    [
        ("We have 120 Employees in Total.", 120, None),
        ("We have 14 locations in Eight States.", 14, None),
        ("We have 28 trucks in Good Condition.", 28, None),
        ("We have 28 trucks in Class 8.", 28, None),
        ("We have 28 trucks in Service.", 28, None),
        ("We have 28 trucks across the Nation.", 28, None),
        ("We have 28 trucks in Winter Storage.", 28, None),
        ("We have 14 locations in Winter.", 14, None),
        ("We have 14 locations in Winter Park.", 14, "in Winter Park"),
        ("We have 14 locations in Three Rivers.", 14, "in Three Rivers"),
        ("We have 14 locations in Spring Hill and Troy.", 14, "in Spring Hill and Troy"),
        ("We have 14 locations in Good Hope.", 14, "in Good Hope"),
        ("We have 28 trucks in New York and Ohio.", 28, "in New York and Ohio"),
    ],
)
async def test_x8_a_word_with_a_capital_is_no_place(
    settings: Settings, line: str, number: int, scope: str | None
) -> None:
    row = await _number(settings, line, number)
    assert (row["status"], row["scope"]) == ("stated", scope)


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ("We have closed all of our 14 locations on Sundays.", "stated"),
        ("We shut all of our 14 shops at noon on Sunday.", "stated"),
        ("We close our 14 locations for the holidays.", "stated"),
        ("We close our 14 locations on July 4.", "stated"),
        ("We will close our 14 locations on December 24.", "stated"),
        ("We close our 14 locations between Christmas and New Year.", "stated"),
        ("We are closing our 14 locations early today.", "stated"),
        ("We closed our 14 locations in March 2020 and reopened in May.", "stated"),
        ("We closed our 14 locations in 2023.", "mentions"),
        ("We closed our 14 locations last winter.", "mentions"),
        ("We closed all of our 14 locations.", "mentions"),
        ("We closed our 14 locations permanently on Friday.", "mentions"),
        ("We sold all of our 14 shops on Friday.", "mentions"),
    ],
)
async def test_x8_shops_closed_for_a_day_are_still_there(
    settings: Settings, line: str, status: str
) -> None:
    assert (await _number(settings, line, 14))["status"] == status


@pytest.mark.parametrize(
    ("sentence", "status"),
    [
        ("We closed our 14 stores and now sell online.", "mentions"),
        ("In the end we shut down all of our 14 stores to focus on wholesale.", "mentions"),
        ("We closed our 14 stores early today.", "stated"),
        ("We closed our 14 stores on Friday for training.", "stated"),
    ],
)
async def test_x4_stores_closed_for_good_are_no_current_count(
    settings: Settings, sentence: str, status: str
) -> None:
    assert (await _number(settings, sentence, 14))["status"] == status


# What one sentence says of two numbers


@pytest.mark.parametrize(
    "line",
    [
        "The brand has 14 locations and we employ 60 people.",
        "The chain has 14 stores and we love every one.",
        "The chain has 14 stores and we own all of them.",
        # The chain can be the one that speaks.
        "The chain has 14 stores and we have 2 stores in Ohio.",
        "The brand has 14 stores and we plan 2 stores for 2099.",
        "The chain has 14 stores and we run 2 stores in Ohio.",
        "The company has 14 stores and we employ 60 people.",
        # The company is the chain.
        "We are a chain that has 14 stores, and we operate 2 stores in Ohio.",
        "We are a family-owned chain that operates 14 stores, and we own 9 stores outright.",
        "Example Company is a chain that has 14 stores, and we operate 2 stores at the airport.",
        "The Example Company chain has 14 stores and we run 2 stores at the airport.",
        # The two numbers count different things.
        "The chain has 14 stores and Example Company operates 2 warehouses.",
        "We operate 2 warehouses and the chain has 14 stores.",
        "We are a hospital system that has 14 locations and we operate 3 clinics on campus.",
        "The chain has 14 stores and we employ 900.",
        "The chain has 14 stores and we manage 900.",
        "The chain has 14 stores and our staff includes 300.",
        "The chain has 14 stores and our team has 9.",
        "The chain has 14 stores, and our fleet has 9.",
    ],
)
async def test_x8_a_brand_that_speaks_of_itself_keeps_its_number(
    settings: Settings, line: str
) -> None:
    assert (await _number(settings, line, 14))["status"] == "stated"


@pytest.mark.parametrize(
    ("line", "number", "status"),
    [
        # Both numbers are for sale, in stock or on order.
        ("We have 40 used trucks and 12 new trucks for sale.", 40, "mentions"),
        ("We have 40 trucks and 12 more vans in stock.", 40, "mentions"),
        ("We have 28 trucks and 14 other vans on the lot.", 28, "mentions"),
        ("We have 28 trucks and 6 vans on order.", 28, "planned"),
        ("We have 28 new trucks and 6 new vans on order.", 28, "planned"),
        ("We have 14 new stores and 6 new restaurants opening in 2099.", 14, "planned"),
        # The count is the one of an earlier year.
        ("We ended 2015 with 40 trucks, up from 30 in 2010.", 40, "past"),
        ("Our team was 140 employees, up from 95 in 2010.", 140, "past"),
        ("In 2015 we operate 40 stores, up from 30 in 2010.", 40, "past"),
        ("We had 28 trucks, up from 12 in 2020.", 28, "past"),
    ],
)
async def test_x4_goods_plans_and_earlier_counts_are_no_current_number(
    settings: Settings, line: str, number: int, status: str
) -> None:
    assert (await _number(settings, line, number))["status"] == status


@pytest.mark.parametrize(
    "line",
    [
        "We have 300 company-owned and franchised locations nationwide.",
        "We have 300 corporate-owned and franchised offices nationwide.",
        "The brand has 300 company-owned locations nationwide.",
        "Our brand includes 300 company-owned offices nationwide.",
    ],
)
async def test_x8_company_owned_sites_of_a_brand_are_its_total(
    settings: Settings, line: str
) -> None:
    data, _ = await _site(settings, line, "Each office is independently owned and operated.")
    assert [(row["low"], row["status"]) for row in data["claims"]] == [(300, "brand_total")]


@pytest.mark.parametrize(
    ("line", "place", "status", "scope"),
    [
        ("Our Dayton team manages 220 homes.", "Dayton, OH 45402", "part", "Dayton team"),
        ("Our Dayton crew runs 220 trucks.", "Dayton, OH 45402", "part", "Dayton crew"),
        # Nothing on the site says that these words are a place.
        ("Our Leasing team manages 220 homes.", "Dayton, OH 45402", "stated", None),
        ("Our Property Management team manages 220 homes.", "Dayton, OH", "stated", None),
        ("Our Example team has 220 employees.", "Dayton, OH 45402", "stated", None),
        ("Our Dayton team manages 220 homes.", "Troy, OH 45373", "stated", None),
    ],
)
async def test_x8_the_team_of_a_place_speaks_for_a_part(
    settings: Settings, line: str, place: str, status: str, scope: str | None
) -> None:
    data, records = await _site(settings, line, f"Visit us at 4 Example Rd, {place}.")
    (row,) = [row for row in data["claims"] if row["low"] == 220]
    assert (row["status"], row["scope"]) == (status, scope)
    assert [_facts(one)["scope"] for one in records] == [scope]


async def test_x4_x8_the_records_alone_tell_every_number_apart(settings: Settings) -> None:
    """Who reads the primitives only must see the unit, the relation, the scope and the dates."""
    _, records = await _site(
        settings,
        "We own 300 apartments.",
        "We manage over 900 apartments.",
        "Our Dayton office manages 220 units.",
        "See our 12 available rentals.",
        "As of March 2026, we operate 14 locations.",
        "We have 8 locations.",
    )
    told = {
        row.value: (row.unit, _facts(row)["status"], _facts(row)["relation"], _facts(row)["scope"])
        for row in records
    }
    assert told == {
        300: ("apartments", "stated", "owned", None),
        900: ("apartments", "stated", "managed", None),
        220: ("units", "part", "managed", "Dayton office"),
        14: ("locations", "stated", None, None),
        8: ("locations", "stated", None, None),
    }
    by_value = {row.value: row for row in records}
    assert (
        _facts(by_value[900])["comparison"] == "more than" and _facts(by_value[900])["high"] is None
    )
    # The day of the fact is in as_of. observed_at is the day the page was read.
    assert _facts(by_value[14])["as_of"] == "2026-03" and _facts(by_value[8])["as_of"] is None
    assert by_value[14].observed_at == by_value[8].observed_at
    assert by_value[14].published_at is None and by_value[14].updated_at is None
    assert [r["low"] for r in _facts(by_value[14])["disagrees_with"]] == [8]
    assert [r["low"] for r in _facts(by_value[8])["disagrees_with"]] == [14]
