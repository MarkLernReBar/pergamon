from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import re
import sqlite3
import struct
import sys
import time
import zipfile
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from conftest import call_adapter
from openpyxl import Workbook  # type: ignore[import-untyped]
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.contracts import AdapterResult
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Dataset, Organization
from pergamon.providers import industry_directories as listings
from pergamon.providers import industry_directory_entries as entries
from pergamon.providers import industry_directory_readers as readers
from pergamon.providers.factory import build_adapters
from pergamon.providers.industry_directories import _ranked
from pergamon.providers.industry_directory_entries import (
    Directory,
    asked_industry,
    closeness,
    directories,
    matched_industries,
    merge_entries,
    parse_place,
    spellings,
)
from pergamon.providers.table_query import Filter

FIND, SEARCH, GET = "directories.find", "listings.search", "listings.get"
Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readers, "PAGE_SECONDS", 0.0)


def table(**changes: Any) -> dict[str, Any]:
    return {
        "id": "ex-electricians",
        "name": "Example electrician register",
        "publisher": "Example State Board",
        "homepage": "https://data.example.com/d/abcd-1234",
        "kind": "license_register",
        "country": "US",
        "regions": ["CO"],
        "industries": {
            "238210": {"words": ["electricians"], "where": {"type": "EC"}},
            "238220": {"words": ["plumbers"], "where": {"type": ["PC", "*PLUMB*"]}},
        },
        "reader": "socrata",
        "base": "https://data.example.com",
        "dataset": "abcd-1234",
        "key_column": "number",
        "name_column": "company",
        "columns": {
            "address.street": "street",
            "address.city": "city",
            "address.region": "state",
            "address.postal_code": "zip",
            "phone": "phone",
            "email": "mail",
            "license.number": "number",
            "size.employees": "staff",
        },
        "active": [{"column": "status", "op": "eq", "value": "Active"}],
        "companies_only": [{"column": "company", "op": "not_null"}],
        "always": ["name", "city"],
        "limits": "Only companies with a license.",
        **changes,
    }


def cards(**changes: Any) -> dict[str, Any]:
    return {
        "id": "ex-movers",
        "name": "Example movers association",
        "publisher": "Example Movers Association",
        "homepage": "https://movers.example.com/members",
        "kind": "association",
        "country": ["US", "CA"],
        "industries": {"484210": {"words": ["movers", "moving companies"]}},
        "reader": "html_cards",
        "base": "https://movers.example.com/members",
        "key_column": {"source": ["a@href"], "pattern": r"/member/(\d+)"},
        "name_column": "h3",
        "columns": {"address.region": ".state", "phone": "a.tel@href", "source_url": "a@href"},
        "pages": {
            "rows": "div.card",
            "frame": "div.list",
            "next": "page",
            "size": 2,
            "filters": {"query": {"param": "q", "loose": True}},
            "max_per_call": 2,
        },
        "always": ["name"],
        "limits": "Members only, so many movers are missing.",
        **changes,
    }


def row(number: int, **changes: Any) -> dict[str, Any]:
    return {
        "number": str(number),
        "company": f"Firm{number} Electric LLC",
        "city": "DENVER",
        "state": "CO",
        "zip": "80202",
        "type": "EC",
        "status": "Active",
        **changes,
    }


def adapter(settings: Settings, handler: Handler, *given: dict[str, Any]) -> Any:
    held = merge_entries({"test": [Directory.model_validate(entry) for entry in given]})
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return listings.IndustryDirectoriesAdapter(settings, http, entries=lambda: held)


def socrata(rows: list[dict[str, Any]], seen: list[str], people: int = 0) -> Handler:
    """A table that answers the count query and pages through its rows."""

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "count(*)" in params["$select"]:
            count = {"total": str(len(rows) + people), "companies": str(len(rows))}
            return httpx.Response(200, json=[count])
        seen.append(params.get("$where", ""))
        start = int(params.get("$offset", 0))
        return httpx.Response(200, json=rows[start : start + int(params["$limit"])])

    return handler


def page(*members: tuple[int, str, str], frame: str = "list") -> httpx.Response:
    body = "".join(
        f'<div class="card"><h3>{name}</h3><a href="/member/{number}">More</a>'
        f'<span class="state">{state}</span><a class="tel" href="tel:303-555-01{number:02}">Call'
        "</a></div>"
        for number, name, state in members
    )
    return httpx.Response(200, html=f'<html><body><div class="{frame}">{body}</div></body></html>')


def names(result: AdapterResult) -> list[str]:
    return [listing["name"] for listing in result.data["listings"]]


# The question reaches the publisher


async def test_filters_reach_the_publisher(settings: Settings) -> None:
    seen: list[str] = []
    held = adapter(
        settings, socrata([row(1, staff="1,200", phone="303-555-0101")], seen, people=4), table()
    )
    result = await call_adapter(
        held,
        SEARCH,
        {
            "industry": "electricians",
            "place": "Denver, CO 80202",
            "query": "Firm1 Elec",
            "needs": ["phone"],
        },
    )
    [where] = seen
    assert "`status` = 'Active'" in where
    assert "`type` = 'EC'" in where
    assert "PLUMB" not in where
    assert "'DENVER'" in where and "`state` in('CO','Colorado'" in where
    assert "starts_with" in where and "80202" in where
    assert "'FIRM1'" in where and "'ELEC'" in where
    assert "`phone` IS NOT NULL" in where and "`company` IS NOT NULL" in where
    assert result.data["listings"][0]["size"] == {"employees": 1200}


async def test_people_are_left_out_and_counted(settings: Settings) -> None:
    held = adapter(settings, socrata([row(1), row(2)], [], people=4), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    [status] = result.data["directories"]
    assert (status["publisher_total"], status["people_left_out"]) == (2, 4)
    assert result.data["complete"] is True
    assert result.page.total == 2 and result.page.next_cursor is None


async def test_a_person_row_that_slips_through_is_never_a_company(settings: Settings) -> None:
    rows = [row(1), row(2, company=None, last_name="Doe")]
    held = adapter(settings, socrata(rows, []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert names(result) == ["Firm1 Electric LLC"]
    assert result.data["directories"][0]["people_left_out"] == 1
    assert "Doe" not in json.dumps(result.data)


async def test_one_listing_shape(settings: Settings) -> None:
    given = row(1, street="1 Main St", phone="(303) 555-0101", mail="info@firm1.example.com")
    held = adapter(settings, socrata([given], []), table())
    result = await call_adapter(held, SEARCH, {"industry": "238210"})
    [listing] = result.data["listings"]
    assert listing == {
        "id": "ex-electricians:1",
        "directory": "ex-electricians",
        "name": "Firm1 Electric LLC",
        "phone": "+13035550101",
        "email": "info@firm1.example.com",
        "address": {
            "street": "1 Main St",
            "city": "DENVER",
            "region": "CO",
            "postal_code": "80202",
            "country": "US",
        },
        "industries": [{"naics": "238210", "words": "electricians"}],
        "license": {"number": "1"},
        "source_url": "https://data.example.com/resource/abcd-1234.json?number=1",
    }
    [organization] = result.primitives
    assert isinstance(organization, Organization)
    assert organization.identifiers == {"listing_id": "ex-electricians:1", "license_number": "1"}


@pytest.mark.parametrize(
    ("address", "kept"),
    [
        ("info@example.com", True),
        ("sales.team@example.com", True),
        ("firm1electric@gmail.com", True),
        ("jane.doe@example.com", True),
        ("smith@gmail.com", True),
        ("not an address", False),
    ],
)
def test_valid_directory_mailboxes_are_kept(address: str, kept: bool) -> None:
    assert (listings.company_email(address, "Firm1 Electric LLC", None) is not None) is kept


def test_published_free_mail_business_addresses_are_kept() -> None:
    assert listings.company_email("smith@gmail.com", "Smith Movers", None) == "smith@gmail.com"
    assert (
        listings.company_email("smithmovers@gmail.com", "Smith Movers", None)
        == "smithmovers@gmail.com"
    )


# Answers that cannot be read


async def test_a_changed_column_raises(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "No such column: company; position: 1"})

    held = adapter(settings, handler, table())
    with pytest.raises(UpstreamError, match="No such column: company"):
        await call_adapter(held, SEARCH, {"industry": "electricians"})


async def test_rows_without_a_promised_fact_raise(settings: Settings) -> None:
    rows = [row(n, city=None) for n in range(8)]
    held = adapter(settings, socrata(rows, []), table())
    with pytest.raises(UpstreamError, match="no longer gives city"):
        await call_adapter(held, SEARCH, {"industry": "electricians"})


async def test_a_count_without_rows_raises(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        counting = "count(*)" in request.url.params["$select"]
        return httpx.Response(200, json=[{"total": "9", "companies": "9"}] if counting else [])

    held = adapter(settings, handler, table())
    with pytest.raises(UpstreamError, match="counts 9 rows and sent none"):
        await call_adapter(held, SEARCH, {"industry": "electricians"})


@pytest.mark.parametrize("entry", [table(), cards()])
async def test_a_block_page_raises(settings: Settings, entry: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<html><body><h1>Just a moment</h1></body></html>")

    held = adapter(settings, handler, entry)
    with pytest.raises(UpstreamError):
        await call_adapter(held, SEARCH, {"directories": [entry["id"]]})


async def test_no_match_is_empty_and_complete(settings: Settings) -> None:
    held = adapter(settings, socrata([], []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert result.data["listings"] == [] and result.data["complete"] is True
    assert result.data["directories"][0]["publisher_total"] == 0
    assert "does not prove" in result.data["notes"][0]


# Several directories


OTHER = {"id": "ex-second", "base": "https://second.example.com"}


def two_hosts(failing: set[str]) -> Handler:
    good = socrata([row(n) for n in range(3)], [])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403) if request.url.host in failing else good(request)

    return handler


async def test_one_failing_directory_leaves_the_others(settings: Settings) -> None:
    held = adapter(settings, two_hosts({"second.example.com"}), table(), table(**OTHER))
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert len(result.data["listings"]) == 3
    assert result.data["complete"] is False
    status = {item["id"]: item["status"] for item in result.data["directories"]}
    assert status == {"ex-electricians": "read", "ex-second": "failed"}
    # The cursor asks the failed one again.
    assert result.page.next_cursor
    assert result.cache_ttl_seconds == 0
    # Only the failed one is left now, so there is nothing to show but the failure.
    with pytest.raises(UpstreamError):
        await call_adapter(
            held, SEARCH, {"industry": "electricians", "cursor": result.page.next_cursor}
        )


async def test_all_failing_raises(settings: Settings) -> None:
    failing = {"data.example.com", "second.example.com"}
    held = adapter(settings, two_hosts(failing), table(), table(**OTHER))
    with pytest.raises(UpstreamError, match="None of the directories could be read") as caught:
        await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert len(caught.value.details) == 2


async def test_a_directory_that_cannot_answer_is_named(settings: Settings) -> None:
    held = adapter(settings, two_hosts(set()), table(), cards(base="https://movers.example.com/m"))
    options = {"directories": ["ex-electricians", "ex-movers"], "industry": "electricians"}
    result = await call_adapter(held, SEARCH, options)
    [_, second] = result.data["directories"]
    assert second["status"] == "skipped" and "does not list electricians" in second["error"]
    assert result.data["complete"] is False
    with pytest.raises(InvalidOptions, match="does not give website"):
        await call_adapter(held, SEARCH, {"industry": "movers", "needs": ["website"]})
    with pytest.raises(InvalidOptions, match="It covers US, not Lyon, France"):
        await call_adapter(
            held, SEARCH, {"directories": ["ex-electricians"], "place": "Lyon, France"}
        )
    with pytest.raises(InvalidOptions, match="Close IDs: ex-electricians"):
        await call_adapter(held, SEARCH, {"directories": ["ex-electrician"]})


async def test_directories_of_the_trade_without_a_needed_fact_are_named(
    settings: Settings,
) -> None:
    without = {key: value for key, value in table()["columns"].items() if key != "phone"}
    second = table(**OTHER, columns=without)
    held = adapter(settings, two_hosts(set()), table(), second)
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "needs": ["phone"]})
    assert result.data["cannot_answer"] == {"ex-second": "It does not give phone."}
    assert result.data["complete"] is False


# The cursor


async def test_the_cursor_reads_every_row_once(settings: Settings) -> None:
    held = adapter(settings, two_hosts(set()), table(), table(**OTHER))
    found: list[str] = []
    options: dict[str, Any] = {"industry": "electricians", "limit": 4}
    for _ in range(5):
        result = await call_adapter(held, SEARCH, options)
        found += [listing["id"] for listing in result.data["listings"]]
        assert result.data["directories"][0]["publisher_total"] == 3
        if result.page.next_cursor is None:
            break
        options["cursor"] = result.page.next_cursor
    assert len(found) == len(set(found)) == 6
    assert result.data["complete"] is True


async def test_a_cursor_with_other_options_is_refused(settings: Settings) -> None:
    held = adapter(settings, socrata([row(n) for n in range(5)], []), table())
    first = await call_adapter(held, SEARCH, {"industry": "electricians", "limit": 2})
    cursor = first.page.next_cursor
    # Another limit is fine. Another question is not.
    more = await call_adapter(
        held, SEARCH, {"industry": "electricians", "limit": 3, "cursor": cursor}
    )
    assert len(more.data["listings"]) == 3
    with pytest.raises(InvalidOptions, match="other options"):
        await call_adapter(held, SEARCH, {"industry": "plumbers", "cursor": cursor})
    with pytest.raises(InvalidOptions, match="cannot be read"):
        await call_adapter(held, SEARCH, {"industry": "electricians", "cursor": "nonsense"})


# Possible matches


async def test_matches_need_more_than_a_name(settings: Settings) -> None:
    rows = [
        row(1, company="Blue Spark Electric LLC", phone="303-555-0101"),
        row(2, company="Blue Spark Electric Inc", phone="303-555-0199"),
        row(3, company="Blue Spark Electric", phone="303-555-0101"),
        row(4, company="Red Wire LLC", phone="303-555-0101"),
        row(5, company="Old Mill Power", street="7 Mill Street", zip="80203-1111"),
        row(6, company="Old Mill Power Co", street="7 MILL ST", zip="80203"),
    ]
    held = adapter(settings, socrata(rows, []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    matches = {
        listing["id"].split(":")[1]: [m.split(":")[1] for m in listing["possible_matches"]]
        for listing in result.data["listings"]
        if "possible_matches" in listing
    }
    # The second row shares only a name, the fourth only a phone.
    assert matches == {"1": ["3"], "3": ["1"], "5": ["6"], "6": ["5"]}
    assert result.data["count"] == 6


def listing(number: int, **changes: Any) -> dict[str, Any]:
    street = {"street": "7 Mill Street", "city": "Denver", "region": "CO", "postal_code": "80203"}
    held = {"id": f"ex-{number}:1", "directory": f"ex-{number}", "name": "Old Mill Power LLC"}
    return {k: v for k, v in (held | {"address": street} | changes).items() if v is not None}


def test_two_lists_of_one_company_show_the_facts_of_both() -> None:
    site = {"website": "https://oldmill.example.com", "domain": "oldmill.example.com"}
    rows = [
        listing(1, phone="+13035550101"),
        listing(2, name="OLD MILL POWER, L.L.C.", **site),
    ]
    shown = {row["id"]: row.get("from_other_lists") for row in listings.add_possible_matches(rows)}
    assert shown["ex-1:1"] == {
        "website": {
            "value": "https://oldmill.example.com",
            "listing": "ex-2:1",
            "matched_on": ["name", "street"],
        }
    }
    assert shown["ex-2:1"]["phone"]["value"] == "+13035550101"
    # The row itself still says only what its own list says.
    assert "website" not in rows[0]


@pytest.mark.parametrize(
    "others",
    [
        # Only a name in one city, another name, the same list, and two lists that differ.
        [listing(2, phone="+13035550101", address={"city": "Denver", "region": "CO"})],
        [listing(2, phone="+13035550101", name="Old Mill Power Tools and Rental LLC")],
        [listing(2, phone="+13035550101", directory="ex-1")],
        [listing(2, phone="+13035550101"), listing(3, phone="+13035550199")],
    ],
)
def test_a_fact_of_another_list_needs_a_safe_match(others: list[dict[str, Any]]) -> None:
    rows = listings.add_possible_matches([listing(1), *others])
    [first] = [row for row in rows if row["id"] == "ex-1:1"]
    assert "from_other_lists" not in first


def test_a_branch_keeps_its_own_phone() -> None:
    away = {"street": "9 High Road", "city": "Boulder", "region": "CO", "postal_code": "80301"}
    site = {"website": "https://oldmill.example.com", "domain": "oldmill.example.com"}
    rows = listings.add_possible_matches(
        [
            listing(1, email="info@oldmill.example.com", phone="+13035550101"),
            listing(2, address=away, phone="+13035550101", **site),
        ]
    )
    added = {row["id"]: row.get("from_other_lists", {}) for row in rows}
    assert "website" in added["ex-1:1"] and "email" not in added["ex-2:1"]


# One listing


async def test_get_reads_one_row_by_its_key(settings: Settings) -> None:
    seen: list[str] = []
    entry = table(key_column=["type", "number"])
    held = adapter(settings, socrata([row(7, status="Expired")], seen), entry)
    result = await call_adapter(held, GET, {"id": "ex-electricians:EC|7"})
    assert seen == ["(`type` = 'EC' AND `number` = '7')"]
    assert result.data["listing"]["id"] == "ex-electricians:EC|7"
    assert result.data["current"] is False
    with pytest.raises(InvalidOptions, match="holds type and number"):
        await call_adapter(held, GET, {"id": "ex-electricians:7"})


async def test_get_finds_a_company_on_a_list_of_one_page(settings: Settings) -> None:
    one_page = cards(
        pages={"rows": "div.card", "frame": "div.list"},
        companies_only=[{"column": "h3", "op": "ne", "value": "Carter Movers"}],
        active_until={"source": [".state"], "pattern": "until (.+)", "date": "%m/%d/%Y"},
    )
    members = [(1, "Alpha Moving", "until 01/31/2020"), (2, "Bravo Van Lines", "until 01/31/2099")]
    held = adapter(settings, lambda request: page(*members, MEMBERS[2]), one_page)
    result = await call_adapter(held, GET, {"id": "ex-movers:2"})
    assert result.data["listing"]["name"] == "Bravo Van Lines"
    assert result.data["current"] is True
    ended = await call_adapter(held, GET, {"id": "ex-movers:1"})
    assert ended.data["current"] is False
    with pytest.raises(ResourceNotFound, match="as a person"):
        await call_adapter(held, GET, {"id": "ex-movers:3"})
    with pytest.raises(ResourceNotFound, match="no company 9"):
        await call_adapter(held, GET, {"id": "ex-movers:9"})


async def test_get_never_returns_a_person_or_another_company(settings: Settings) -> None:
    person = adapter(settings, socrata([row(7, company=None)], []), table())
    with pytest.raises(ResourceNotFound, match="as a person"):
        await call_adapter(person, GET, {"id": "ex-electricians:7"})
    other = adapter(settings, socrata([row(8)], []), table())
    with pytest.raises(UpstreamError, match="another company"):
        await call_adapter(other, GET, {"id": "ex-electricians:7"})
    none = adapter(settings, socrata([], []), table())
    with pytest.raises(ResourceNotFound):
        await call_adapter(none, GET, {"id": "ex-electricians:7"})


@pytest.mark.parametrize("asked", ["Mc Lean, VA", "McLean, VA", "MCLEAN, VA"])
async def test_one_city_is_found_in_every_spelling(settings: Settings, asked: str) -> None:
    lines = ["number,company,city,type", "1,A LLC,McLean,EC", "2,B LLC,MC LEAN,EC"]
    lines += ['3,C LLC,"McLean,",EC', "4,D LLC,McKenney,EC"]
    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/a.csv",
        header=["number", "company", "city", "type"],
        regions=["VA"],
        active=[],
        columns={"address.city": "city"},
    )
    held = adapter(settings, lambda r: httpx.Response(200, text="\n".join(lines)), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": asked})
    assert names(result) == ["A LLC", "B LLC", "C LLC"]
    # The comma that some tables leave behind the city is not part of its name.
    assert result.data["listings"][2]["address"]["city"] == "McLean"


async def test_a_list_next_to_the_trade_is_named_but_not_read(settings: Settings) -> None:
    def trade(name: str, *words: str) -> dict[str, Any]:
        return table(id=name, industries={"238220": {"words": list(words)}})

    held = adapter(
        settings,
        socrata([row(1)], []),
        trade("ex-hvac", "HVAC contractors"),
        trade("ex-plumbers", "plumbers"),
    )
    result = await call_adapter(held, SEARCH, {"industry": "plumbers"})
    assert [entry["id"] for entry in result.data["directories"]] == ["ex-plumbers"]
    assert result.data["related_directories"] == {"ex-hvac": ["HVAC contractors"]}
    # On its own it is still the best answer, and the report says to check it.
    alone = adapter(settings, socrata([row(1)], []), trade("ex-hvac", "HVAC contractors"))
    result = await call_adapter(alone, SEARCH, {"industry": "plumbers"})
    assert "Check" in result.data["directories"][0]["trade_fit"]


async def test_a_postal_code_puts_the_list_of_its_state_first(settings: Settings) -> None:
    whole = table(id="ex-whole-country", regions=[])
    held = adapter(settings, socrata([row(1)], []), whole, table())
    for place in ("80202", "Denver, CO", "Colorado"):
        result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": place})
        found = [entry["id"] for entry in result.data["directories"]]
        assert found == ["ex-electricians", "ex-whole-country"], place


# Web pages


MEMBERS = [
    (1, "Alpha Moving", "CO"),
    (2, "Bravo Van Lines", "TX"),
    (3, "Carter Movers", "CO"),
    (4, "Delta Moving", "TX"),
    (5, "Echo Movers", "CO"),
]


def member_site(asked: list[str]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        number = int(request.url.params.get("page", 1))
        return page(*MEMBERS[(number - 1) * 2 : number * 2])

    return handler


async def test_cards_are_read_page_by_page_up_to_a_cap(settings: Settings) -> None:
    asked: list[str] = []
    held = adapter(settings, member_site(asked), cards())
    options: dict[str, Any] = {"industry": "movers", "place": "Colorado"}
    first = await call_adapter(held, SEARCH, options)
    assert names(first) == ["Alpha Moving", "Carter Movers"]
    [status] = first.data["directories"]
    assert (status["pages_read"], status["read_up_to"]) == (2, "page 2")
    assert status["left_out"] == {"another place": 2}
    assert status["checked_here"] == ["country", "region"]
    assert first.data["complete"] is False
    second = await call_adapter(held, SEARCH, {**options, "cursor": first.page.next_cursor})
    assert names(second) == ["Echo Movers"] and second.data["complete"] is True
    assert second.data["listings"][0]["phone"] == "+13035550105"
    assert second.data["listings"][0]["source_url"] == "https://movers.example.com/member/5"
    assert len(asked) == 3


async def test_a_partly_used_page_goes_on_where_it_stopped(settings: Settings) -> None:
    held = adapter(settings, member_site([]), cards())
    found: list[str] = []
    options: dict[str, Any] = {"industry": "movers", "limit": 1}
    while True:
        result = await call_adapter(held, SEARCH, options)
        found += names(result)
        if not result.page.next_cursor:
            break
        options["cursor"] = result.page.next_cursor
    assert found == [name for _, name, _ in MEMBERS]


async def test_the_site_search_gets_one_word_and_the_rest_is_checked(settings: Settings) -> None:
    asked: list[str] = []
    held = adapter(settings, member_site(asked), cards())
    result = await call_adapter(held, SEARCH, {"industry": "movers", "query": "van bravo"})
    assert names(result) == ["Bravo Van Lines"]
    assert parse_qs(httpx.URL(asked[0]).query.decode())["q"] == ["bravo"]


async def test_a_card_that_lost_its_name_raises(settings: Settings) -> None:
    held = adapter(settings, lambda _: page((1, "", "CO"), (2, "", "TX")), cards())
    with pytest.raises(UpstreamError, match="had a company name"):
        await call_adapter(held, SEARCH, {"industry": "movers"})


async def test_an_empty_list_is_told_from_a_changed_page(settings: Settings) -> None:
    empty = adapter(settings, lambda _: page(), cards())
    result = await call_adapter(empty, SEARCH, {"industry": "movers", "query": "zulu"})
    assert result.data["count"] == 0 and result.data["complete"] is True
    # Nothing was asked of the site, so a list without a single company cannot be right.
    with pytest.raises(UpstreamError, match="without its company list"):
        await call_adapter(empty, SEARCH, {"industry": "movers"})
    changed = adapter(settings, lambda _: page((1, "Alpha Moving", "CO"), frame="new"), cards())
    with pytest.raises(UpstreamError, match="without its company list"):
        await call_adapter(changed, SEARCH, {"industry": "movers"})


async def test_lists_by_state_read_only_the_state_that_was_asked(settings: Settings) -> None:
    asked: list[str] = []
    walk = {"rows": "div.card", "frame": "div.list", "each": {"region": {"CO": "6", "TX": "44"}}}
    entry = cards(base="https://movers.example.com/state/{region}", pages=walk)
    held = adapter(settings, member_site(asked), entry)
    await call_adapter(held, SEARCH, {"industry": "movers", "place": "Texas"})
    assert asked == ["https://movers.example.com/state/44"]
    everything = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert everything.data["directories"][0]["left_out"] == {"the same row again": 2}


async def test_the_page_of_one_company_holds_more(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/member/9":
            return httpx.Response(404)
        html = '<h1>Alpha Moving</h1><a class="web" href="https://alpha.example.com/">Site</a>'
        return httpx.Response(200, html=html)

    columns = {"name": "h1", "website": "a.web@href"}
    item = {"url": "https://movers.example.com/member/{key}", "columns": columns}
    held = adapter(settings, handler, cards(item=item))
    result = await call_adapter(held, GET, {"id": "ex-movers:1"})
    assert result.data["listing"]["website"] == "https://alpha.example.com/"
    assert result.data["listing"]["domain"] == "alpha.example.com"
    with pytest.raises(ResourceNotFound):
        await call_adapter(held, GET, {"id": "ex-movers:9"})
    with pytest.raises(InvalidOptions, match=r"Use listings\.get"):
        await call_adapter(held, SEARCH, {"industry": "movers", "needs": ["website"]})


async def test_geodirectory_preset(settings: Settings) -> None:
    asked: list[httpx.URL] = []
    member = {
        "id": 5,
        "title": {"raw": "Alpha &amp; Sons Moving"},
        "city": "Denver",
        "region": "Colorado",
        "country": "United States",
        "website": "alpha.example.com",
        "post_category": [{"name": "Uncategorized"}, {"name": "Piano moving"}],
        "link": "https://site.example.com/m/alpha/",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url)
        return httpx.Response(200, json=[member], headers={"x-wp-total": "1"})

    base = {k: v for k, v in cards().items() if k not in ("reader", "columns", "pages")}
    del base["key_column"], base["name_column"]
    url = "https://site.example.com/wp-json/geodir/v2/members"
    held = adapter(settings, handler, {**base, "preset": "geodirectory", "base": url})
    result = await call_adapter(held, SEARCH, {"industry": "movers", "place": "Denver, CO"})
    [listing] = result.data["listings"]
    assert listing["name"] == "Alpha & Sons Moving"
    assert listing["services"] == ["Piano moving"]
    assert listing["address"] == {"city": "Denver", "region": "CO", "country": "US"}
    assert asked[0].params["region"] == "Colorado" and asked[0].params["city"] == "Denver"
    assert result.data["complete"] is True


async def test_schema_org_marks_from_a_sitemap(settings: Settings) -> None:
    mark = {"@type": "MovingCompany", "name": "Alpha Moving", "telephone": "303-555-0101"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/sitemap.xml":
            links = "".join(
                f"<url><loc>https://movers.example.com/{path}</loc></url>"
                for path in ("about", "firm/alpha-moving", "firm/bravo")
            )
            return httpx.Response(200, text=f"<urlset>{links}</urlset>")
        assert request.url.path == "/firm/alpha-moving"
        script = json.dumps({"@graph": [mark]})
        return httpx.Response(200, html=f'<script type="application/ld+json">{script}</script>')

    entry = cards(
        reader="schema_org",
        key_column="@page",
        name_column="name",
        columns={"phone": "telephone"},
        pages={
            "sitemap": "https://movers.example.com/sitemap.xml",
            "company_page": "/firm/",
            "types": ["MovingCompany"],
        },
    )
    result = await call_adapter(
        adapter(settings, handler, entry), SEARCH, {"industry": "movers", "query": "alpha"}
    )
    assert names(result) == ["Alpha Moving"] and result.data["complete"] is True


# The other table readers


async def test_ckan_sends_sql_and_checks_the_rest_without_it(settings: Settings) -> None:
    sent: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        sent.append(params)
        records: list[dict[str, Any]] = [row(1), row(2, type="PC"), row(3, status="Old")]
        if "count(*)" in params.get("sql", ""):
            records = [{"total": "3", "companies": 3}]
        return httpx.Response(
            200, json={"success": True, "result": {"records": records, "total": 3}}
        )

    held = adapter(settings, handler, table(reader="ckan"))
    await call_adapter(held, SEARCH, {"industry": "electricians", "place": "Denver, CO"})
    assert "\"status\" = 'Active'" in sent[0]["sql"] and "IN ('denver')" in sent[0]["sql"]

    sent.clear()
    plain = adapter(settings, handler, table(reader="ckan", sql=False))
    result = await call_adapter(plain, SEARCH, {"industry": "electricians"})
    assert json.loads(sent[0]["filters"]) == {"status": ["Active"], "type": ["EC"]}
    assert "companies" in result.data["directories"][0]["checked_here"]


async def test_dkan_checks_choices_here(settings: Settings) -> None:
    sent: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params)
        rows = [row(1), row(2, type="PC"), row(3, type="MASTER PLUMBER")]
        return httpx.Response(200, json={"results": rows, "count": 3})

    held = adapter(settings, handler, table(reader="dkan"))
    result = await call_adapter(held, SEARCH, {"industry": "plumbers"})
    assert sent[0]["conditions[0][property]"] == "status"
    assert [listing["id"] for listing in result.data["listings"]] == [
        "ex-electricians:2",
        "ex-electricians:3",
    ]
    assert result.data["directories"][0]["left_out"] == {"another trade": 1}


async def test_opendatasoft_and_data_fair_send_the_question(settings: Settings) -> None:
    sent: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params)
        if request.url.path.endswith("/lines"):
            return httpx.Response(200, json={"results": [row(1)], "total": 1})
        return httpx.Response(200, json={"results": [row(1)], "total_count": 1})

    question = {"industry": "electricians", "query": "firm1"}
    opendatasoft = adapter(settings, handler, table(reader="opendatasoft"))
    assert names(await call_adapter(opendatasoft, SEARCH, question)) == ["Firm1 Electric LLC"]
    assert "Active" in sent[0]["where"] and "FIRM1" in sent[0]["where"]
    sent.clear()
    data_fair = adapter(settings, handler, table(reader="data_fair"))
    assert names(await call_adapter(data_fair, SEARCH, question)) == ["Firm1 Electric LLC"]
    assert 'type:("EC")' in sent[0]["qs"] and "*FIRM1*" in sent[0]["qs"]


async def test_a_file_is_filtered_and_a_lost_column_raises(settings: Settings) -> None:
    columns = ["number", "company", "street", "city", "state", "zip", "phone", "mail", "staff"]
    columns += ["type", "status"]
    text = ",".join(columns) + "\n"
    for number, status in ((1, "Active"), (2, "Expired"), (3, "Active")):
        name = "" if number == 3 else f"Firm{number} Electric"
        text += f"{number},{name},1 Main St,Denver,CO,80202,,,,EC,{status}\n"

    def file(content: str) -> Handler:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text=content, headers={"content-type": "text/csv"})

        return handler

    entry = table(reader="table_file", dataset=None, base="https://data.example.com/list.csv")
    held = adapter(settings, file(text), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert names(result) == ["Firm1 Electric"]
    assert result.data["directories"][0]["people_left_out"] == 1
    changed = adapter(settings, file(text.replace("company", "firm")), entry)
    with pytest.raises(UpstreamError, match="without the column 'company'"):
        await call_adapter(changed, SEARCH, {"industry": "electricians"})


async def test_text_dates_are_compared_as_days(settings: Settings) -> None:
    seen: list[str] = []
    until = {"source": ["ends"], "date": "%m/%d/%Y"}
    held = adapter(settings, socrata([row(1)], seen), table(active_until=until))
    await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert (
        "substring(`ends`, 7, 4) || substring(`ends`, 1, 2) || substring(`ends`, 4, 2) >= '20"
        in seen[0]
    )
    ended = readers.NotEnded("ends", "%m/%d/%Y", date(2026, 6, 30))
    assert readers.holds(ended, {"ends": "06/30/2026"})
    assert not readers.holds(ended, {"ends": "12/31/2025"})
    assert not readers.holds(ended, {"ends": "soon"})


# Finding directories


async def test_find_puts_readable_first_and_marks_what_nobody_opened(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def known(name: str, seen: str) -> entries.CatalogEntry:
        return entries.CatalogEntry(
            name=name,
            publisher="Example Guild",
            url="https://guild.example.com/",
            group="construction",
            words=("electricians",),
            kind="association",
            country=("US",),
            status="not_built",
            seen=seen,  # type: ignore[arg-type]
        )

    source = entries.Elsewhere(
        id="ex-elsewhere",
        name="Electricians in another source",
        industries={"238210": ("electricians",)},
        places=("US",),
        provider="fdic-banks",
        capability="institutions.search",
        options={"state": "{state}", "name": "{query}"},
        must_have=("query",),
        has=("name",),
    )
    guilds = (known("A guild", "search_result"), known("B guild", "opened"))
    monkeypatch.setattr(listings, "catalog", lambda: guilds)
    monkeypatch.setattr(listings, "elsewhere", lambda: (source,))

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError("find contacts nobody")

    held = adapter(settings, refuse, table(), cards())
    options = {"industry": "electrician", "place": "Denver, CO", "needs": ["phone", "website"]}
    result = await call_adapter(held, FIND, options)
    rows = result.data["directories"]
    assert [item["status"] for item in rows] == ["readable", "elsewhere", "not_built", "not_built"]
    assert rows[0]["next"]["options"] == {
        "directories": ["ex-electricians"],
        "industry": "electrician",
        "place": "Denver, CO",
        "needs": ["phone"],
    }
    assert rows[1]["next"]["options"] == {"state": "CO"} and rows[1]["add_first"] == ["query"]
    assert [item["name"] for item in rows[2:]] == ["B guild", "A guild"]
    assert rows[3]["opened"] is False and "Never opened" in rows[3]["checked"]
    assert result.data["totals"]["never_opened"] == 1
    assert "1 of these were only seen in a search result" in result.data["notes"][0]
    assert all(isinstance(item, Dataset) for item in result.primitives)

    only = await call_adapter(held, FIND, {"status": "not_built", "limit": 1})
    assert only.page.next_cursor == "1" and only.page.total == 2
    nothing = await call_adapter(held, FIND, {"industry": "dentists"})
    assert "does not prove" in nothing.data["notes"][0]


# The data files


def test_shipped_entries_are_valid_and_easy_to_find() -> None:
    held = entries.directories()
    assert {"ny-dmv-facilities", "co-professional-licenses", "ct-vehicle-dealers"} <= held.keys()
    for entry in held.values():
        for code, industry in entry.industries.items():
            for words in industry.words:
                fits = entries.closeness(asked_industry(words), [code], industry.words)
                assert fits, (entry.id, words)
    assert entries.catalog()


def test_lists_elsewhere_name_registered_operations(settings: Settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    models = {
        (held.provider_id, capability.id): capability.input_model
        for held in build_adapters(settings, http)
        for capability in held.descriptor.capabilities
    }
    place = parse_place("Denver, CO 80202")
    ids = [source.id for source in entries.elsewhere()]
    assert len(ids) == len(set(ids))
    for source in entries.elsewhere():
        options, missing = listings.filled_options(source, place, "example")
        assert not missing
        models[(source.provider, source.capability)].model_validate(options)


def test_an_id_can_be_used_once() -> None:
    entry = Directory.model_validate(table())
    with pytest.raises(ValueError, match=r"is in a\.json and in b\.json"):
        merge_entries({"a.json": [entry], "b.json": [entry]})


@pytest.mark.parametrize(
    "changes",
    [
        {"surprise": 1},
        {"columns": {"fax": "fax"}},
        {"always": ["website"]},
        {"base": "http://data.example.com"},
        {"dataset": None},
        {"key_column": {"source": ["number"], "pattern": "(.)"}},
        {"counted": 5},
        {"repeats": True, "sql": False},
        {"newest": "export_date", "reader": "opendatasoft"},
        {"company_words": {"company": ["*"]}},
        {"cities": ["Denver"], "regions": []},
        {"file_host": "files.example.com"},
        {"columns": {"source_url": {"source": ["number"], "template": "https://example.com/"}}},
    ],
)
def test_wrong_entries_are_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Directory.model_validate(table(**changes))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Loveland, CO", ("US", "CO", "Loveland", None, None)),
        ("80537", ("US", None, None, "80537", None)),
        ("Suffolk County, NY", ("US", "NY", None, None, "Suffolk")),
        ("Ontario", ("CA", "ON", None, None, None)),
        ("Toronto, ON M8Z 1J7", ("CA", "ON", "Toronto", "M8Z 1J7", None)),
        ("Lyon, France", ("FR", None, "Lyon", None, None)),
        ("Denver CO 80202", ("US", "CO", "Denver", "80202", None)),
        ("  denver co ", ("US", "CO", "denver", None, None)),
        ("80202-1234", ("US", None, None, "80202", None)),
        ("Toronto ON M8Z1J7", ("CA", "ON", "Toronto", "M8Z 1J7", None)),
        ("75001 Paris, France", ("FR", None, "Paris", "75001", None)),
        ("Paris 75001, France", ("FR", None, "Paris", "75001", None)),
        ("Ile de France, France", ("FR", "Île-de-France", None, None, None)),
        ("London SW1A 1AA, UK", ("GB", None, "London", "SW1A 1AA", None)),
        ("Washington, D.C.", ("US", "DC", "Washington", None, None)),
        ("NYC", ("US", "NY", "New York City", None, None)),
        ("Brisbane QLD 4000, Australia", ("AU", "QLD", "Brisbane", "4000", None)),
        ("Queensland", ("AU", "QLD", None, None, None)),
        ("Perth, WA, Australia", ("AU", "WA", "Perth", None, None)),
        ("Vancouver, WA", ("US", "WA", "Vancouver", None, None)),
        ("Ontario, CA", ("US", "CA", "Ontario", None, None)),
        ("Springfield", (None, None, "Springfield", None, None)),
        ("orleans parish la", ("US", "LA", None, None, "orleans")),
    ],
)
def test_places(text: str, expected: tuple[str | None, ...]) -> None:
    place = parse_place(text)
    found = (place.country, place.region, place.city, place.postal_code, place.county)
    assert found == expected


@pytest.mark.parametrize(
    ("text", "advice"),
    [
        ("75001 Paris", "Add the country"),
        ("Denver Colorado", "Put a comma before the state"),
        ("1 Main St, Denver, CO", "city, state or city, country"),
        (" , ", "place is empty"),
    ],
)
def test_unclear_places_say_what_to_write(text: str, advice: str) -> None:
    with pytest.raises(InvalidOptions, match=advice):
        parse_place(text)


@pytest.mark.parametrize(
    ("text", "state"),
    [("60601", "IL"), ("12186", "NY"), ("M8Z 1J7", "ON"), ("75001, France", None)],
)
def test_a_postal_code_tells_the_state(text: str, state: str | None) -> None:
    assert parse_place(text).home == state


def test_city_spellings_cover_accents_and_hyphens() -> None:
    assert {"Montréal", "MONTRÉAL", "Montreal", "MONTREAL"} <= set(spellings("Montréal"))
    assert {"St. Louis", "SAINT LOUIS", "St Louis"} <= set(spellings("Saint Louis"))
    assert {"Winston-Salem", "WINSTON SALEM"} <= set(spellings("Winston-Salem"))
    assert {"McLean", "Mc Lean", "MC LEAN"} <= set(spellings("McLean")) & set(spellings("Mc Lean"))
    assert {"La Porte", "LAPORTE"} <= set(spellings("La Porte")) & set(spellings("LaPorte"))
    assert len(spellings("Detroit")) == 3 and "De s Moines" not in spellings("Des Moines")
    assert parse_place("Montreal, QC").city_names == parse_place("Montréal, QC").city_names
    assert "manhattan" in parse_place("New York, NY").city_names
    assert "brooklyn" not in parse_place("New York, NY").city_names
    assert "brooklyn" in parse_place("NYC").city_names


# How well a trade fits


@pytest.mark.parametrize(
    ("industry", "code", "words", "fit"),
    [
        ("roofers", "238160", ["roofing contractors"], 4),
        ("roofers", "238", ["specialty contractors"], 1),
        ("moving company", "484210", ["movers"], 4),
        ("moving company", "423840", ["moving company suppliers"], 1),
        ("salon", "812112", ["hair salons"], 3),
        ("salon", "423850", ["salon equipment suppliers"], 1),
        ("hvac", "238220", ["HVAC contractors"], 4),
        ("hvac", "333415", ["furnace makers"], 1),
        ("dentist", "62", ["nonprofit health services"], 0),
        ("dentists", "621210", ["dental offices"], 4),
        ("commercial cleaning", "561720", ["residential cleaning"], 2),
        ("used cars", "423140", ["used car parts"], 1),
        ("computer consultants", "541611", ["management consultants"], 0),
        ("general contractors", "622110", ["general hospitals"], 0),
        ("solar installers", "238220", ["plumbers"], 1),
        ("238210", "238210", ["electricians"], 3),
        ("238210", "238", ["specialty contractors"], 1),
        # A code for the rest holds trades that have nothing in common.
        ("pool builders", "238990", ["sign installers"], 0),
        ("pool builders", "238990", ["swimming pool builders"], 3),
        ("238990", "238990", ["sign installers"], 3),
        ("dialysis centers", "621492", ["kidney care centers"], 1),
        # A shared code is not enough, and neither is a word for what many firms do.
        ("tennis clubs", "713940", ["gyms", "health clubs"], 1),
        ("garage door companies", "238350", ["finish carpentry contractors"], 1),
        ("heavy truck repair shops", "811111", ["auto repair shops"], 1),
        ("hotel management companies", "721110", ["hotels"], 1),
        ("casework manufacturers", "339", ["other manufacturers", "manufacturers"], 1),
        ("driving schools", "611692", ["defensive driving schools"], 3),
        ("solar contractors", "238210", ["residential solar contractors"], 4),
        ("used car dealers", "441120", ["car dealers"], 2),
        ("food manufacturers", "311811", ["bakeries"], 2),
        ("lawyers", "541110", ["law firms"], 4),
        # Two names of one trade are one trade. Two trades with one code are not.
        ("electricians", "238210", ["electrical contractors"], 4),
        ("day care centers", "624410", ["child care centers"], 5),
        ("plumbers", "238220", ["HVAC contractors"], 2),
        ("travel agencies", "561320", ["travel nurse agencies"], 1),
        ("restaurants", "722410", ["restaurant bars"], 2),
    ],
)
def test_how_well_a_trade_fits(industry: str, code: str, words: list[str], fit: int) -> None:
    entry = Directory.model_validate(table(industries={code: {"words": words}}))
    assert matched_industries(entry, asked_industry(industry))[0] == fit


def test_short_names_of_a_trade() -> None:
    assert closeness(asked_industry("MSP"), ["541513"], ["managed IT service providers"]) == 5
    assert closeness(asked_industry("MSP"), ["513210"], ["software publishers"]) == 0
    for vague in ("company", "services", "local businesses"):
        with pytest.raises(InvalidOptions, match="industry needs a trade"):
            asked_industry(vague)


async def test_a_wider_list_is_named_and_read_only_when_nothing_fits_better(
    settings: Settings,
) -> None:
    wide = table(**OTHER, industries={"238": {"words": ["specialty contractors"]}})
    held = adapter(settings, two_hosts(set()), table(), wide)
    better = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert [item["id"] for item in better.data["directories"]] == ["ex-electricians"]
    assert better.data["related_directories"] == {"ex-second": ["specialty contractors"]}
    assert better.data["complete"] is True
    only = await call_adapter(held, SEARCH, {"industry": "roofers"})
    [status] = only.data["directories"]
    assert status["id"] == "ex-second" and "specialty contractors" in status["wider_trade"]
    assert any("wider trade" in note for note in only.data["notes"])


def test_search_needs_a_trade_or_a_directory() -> None:
    with pytest.raises(ValidationError, match="Give industry, directories or both"):
        listings.SearchOptions(place="Colorado")


@pytest.mark.parametrize("field", ["place", "query", "industry"])
def test_control_signs_are_refused(field: str) -> None:
    given = {"industry": "electricians", field: "Denver\x00"}
    with pytest.raises(ValidationError, match="control characters"):
        listings.SearchOptions.model_validate(given)


# Text from a question stays text


HOSTILE = "x' OR 1=1 --"


def sql_of(entry: dict[str, Any], asked: readers.Question, reader: type[readers.SqlReader]) -> str:
    held = reader(None, None)  # type: ignore[arg-type]
    held_entry = Directory.model_validate(entry)
    parts = readers.table_parts(held_entry, asked)
    return " AND ".join(held._sql(held_entry, node) for node in parts.values())


@pytest.fixture
def database() -> sqlite3.Connection:
    """The text functions of CKAN on a small local table."""

    def translate(text: str | None, old: str, new: str) -> str | None:
        changes = {ord(a): new[n] if n < len(new) else None for n, a in enumerate(old)}
        return None if text is None else text.translate(changes)

    held = sqlite3.connect(":memory:")
    held.create_function("translate", 3, translate)
    held.create_function("lower", 1, lambda text: text and text.lower())
    held.create_function("btrim", 1, lambda text: text and text.strip())
    held.execute("CREATE TABLE firms (number, city, ends)")
    return held


@pytest.mark.parametrize(
    "place", [f"{HOSTILE}, CO", "O'Fallon, CO", 'a"b`c, CO', "%, CO", "\\, CO"]
)
def test_a_place_cannot_leave_its_quotes(place: str, database: sqlite3.Connection) -> None:
    entry = table(columns={"address.city": "city"}, active=[], companies_only=[], always=["city"])
    city = parse_place(place).city
    database.executemany("INSERT INTO firms (city) VALUES (?)", [(city,), ("Denver",)])
    where = sql_of(entry, readers.Question(place=parse_place(place)), readers.Ckan)
    found = database.execute(f"SELECT city FROM firms WHERE {where}").fetchall()
    assert found == [(city,)]
    soql = sql_of(entry, readers.Question(place=parse_place(place)), readers.Socrata)
    # Every quote inside a value is doubled, so the number of quotes is even.
    assert soql.count("'") % 2 == 0


def test_accents_and_blanks_do_not_hide_a_city(database: sqlite3.Connection) -> None:
    entry = table(columns={"address.city": "city"}, active=[], companies_only=[], always=["city"])
    held = ["Montréal", " MONTREAL ", "Saint-Jérôme", "ST-JEROME", "St. Jérôme", "Laval"]
    database.executemany("INSERT INTO firms (city) VALUES (?)", [(city,) for city in held])
    for place, count in (("Montreal, QC", 2), ("Saint-Jerome, QC", 3)):
        where = sql_of(entry, readers.Question(place=parse_place(place)), readers.Ckan)
        found = database.execute(f"SELECT city FROM firms WHERE {where}").fetchall()
        assert len(found) == count, where


async def test_data_fair_and_opendatasoft_keep_hostile_text_inside_quotes(
    settings: Settings,
) -> None:
    sent: list[httpx.QueryParams] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params)
        return httpx.Response(200, json={"results": [], "total": 0, "total_count": 0})

    question = {"industry": "electricians", "place": 'x") OR (a:"b, CO', "query": "a*b OR c)"}
    for reader, name in (("data_fair", "qs"), ("opendatasoft", "where")):
        sent.clear()
        await call_adapter(adapter(settings, handler, table(reader=reader)), SEARCH, question)
        given = sent[0][name]
        assert 'x\\") OR' in given or 'x"") OR' in given, given
        assert "a*b OR c)" not in given


# Text dates


@pytest.mark.parametrize("layout", ["%m/%d/%Y", "%d-%m-%Y", "%Y/%m/%d"])
@pytest.mark.parametrize("begins", [False, True])
def test_text_dates_without_zeros_are_compared_at_the_publisher(
    layout: str, begins: bool, database: sqlite3.Connection
) -> None:
    today = date(2026, 6, 9)
    days = [today + timedelta(days=n) for n in (-400, -100, -8, -1, 0, 1, 2, 25, 130, 200, 700)]
    texts = []
    for day in days:
        full = day.strftime(layout)
        parts = {"%Y": str(day.year), "%m": str(day.month), "%d": str(day.day)}
        short = layout
        for code, part in parts.items():
            short = short.replace(code, part)
        texts += [full, short, f"{full} 00:00"]
    texts += ["soon", ""]
    database.executemany("INSERT INTO firms (ends) VALUES (?)", [(text,) for text in texts])
    node = readers.NotEnded("ends", layout, today, begins)
    where = readers.day_sql(node, "ends", "substr", "length")
    found = [text for (text,) in database.execute(f"SELECT ends FROM firms WHERE {where}")]
    wanted = [text for text in texts if text and readers.holds(node, {"ends": text})]
    assert found == wanted and len(found) > 5


def test_only_dates_with_three_parts_can_be_compared() -> None:
    node = readers.NotEnded("ends", "%b %d", date(2026, 6, 9))
    with pytest.raises(InvalidOptions, match="cannot be compared"):
        readers.day_sql(node, "ends", "substr", "length")


# Cursors and IDs that somebody changed


@pytest.mark.parametrize(
    "position",
    [
        ["abc"],
        [-1, None, None],
        [1.5, None, None],
        [True, None, None],
        [{"a": 1}, None, None],
        [0],
        [0, "many", None],
        [0, None, 5],
        [10**30, None, None],
        "text",
    ],
)
async def test_a_changed_position_is_refused(settings: Settings, position: Any) -> None:
    held = adapter(settings, socrata([row(n) for n in range(5)], []), table())
    options = {"industry": "electricians", "limit": 2}
    first = await call_adapter(held, SEARCH, options)
    cursor = json.loads(base64.urlsafe_b64decode(first.page.next_cursor))
    cursor["at"]["ex-electricians"][0] = position
    changed = base64.urlsafe_b64encode(json.dumps(cursor).encode()).decode()
    with pytest.raises(InvalidOptions, match="cannot be read"):
        await call_adapter(held, SEARCH, {**options, "cursor": changed})


async def test_a_cursor_that_is_not_ours_is_refused(settings: Settings) -> None:
    held = adapter(settings, socrata([row(1)], []), table())
    texts = ["[" * 5000, "[1]", "null", '{"v":1}', '{"v":1,"q":"","all":[],"at":[],"d":"today"}']
    for text in texts:
        cursor = base64.urlsafe_b64encode(text.encode()).decode()
        with pytest.raises(InvalidOptions):
            await call_adapter(held, SEARCH, {"industry": "electricians", "cursor": cursor})


@pytest.mark.parametrize(
    "key", ["../admin", "..", "about", "1/../../x", "%2e%2e/x", "1?a=b", "1#x"]
)
async def test_a_made_up_key_opens_no_other_page(settings: Settings, key: str) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"opened {request.url}")

    item = {"url": "https://movers.example.com/member/{key}", "columns": {"name": "h1"}}
    held = adapter(settings, refuse, cards(item=item))
    with pytest.raises((InvalidOptions, ResourceNotFound)):
        await call_adapter(held, GET, {"id": f"ex-movers:{key}"})


async def test_a_key_with_odd_letters_comes_back_whole(settings: Settings) -> None:
    asked: list[str] = []
    odd = "A  1|b%20 'x' "
    held = adapter(settings, socrata([row(1) | {"number": odd}], asked), table())
    [listing] = (await call_adapter(held, SEARCH, {"industry": "electricians"})).data["listings"]
    again = await call_adapter(held, GET, {"id": listing["id"]})
    assert again.data["listing"]["id"] == listing["id"]
    assert "'A  1|b%20 ''x'' '" in asked[-1]
    with pytest.raises(InvalidOptions, match="too long"):
        await call_adapter(held, GET, {"id": "ex-electricians:" + "9" * 700})


# Publishers that fail in other ways


@pytest.mark.parametrize("reader", ["socrata", "ckan", "opendatasoft", "data_fair", "dkan"])
@pytest.mark.parametrize(
    "body", [{"success": False, "error": {"message": "down"}}, {"error_code": "X"}, None, "sorry"]
)
async def test_an_error_with_status_200_raises(settings: Settings, reader: str, body: Any) -> None:
    held = adapter(settings, lambda _: httpx.Response(200, json=body), table(reader=reader))
    with pytest.raises(UpstreamError):
        await call_adapter(held, SEARCH, {"industry": "electricians"})


@pytest.mark.parametrize("fault", [httpx.ProxyError("refused"), httpx.DecodingError("bad")])
async def test_a_broken_connection_leaves_the_other_directory(
    settings: Settings, fault: Exception
) -> None:
    good = two_hosts(set())

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "second.example.com":
            raise fault
        return good(request)

    held = adapter(settings, handler, table(), table(**OTHER))
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert [item["status"] for item in result.data["directories"]] == ["read", "failed"]
    assert result.data["complete"] is False and result.data["count"] == 3


async def test_a_slow_publisher_does_not_hold_the_others(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = two_hosts(set())

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "second.example.com":
            await asyncio.sleep(30)
        return good(request)

    monkeypatch.setattr(listings, "_CALL_SECONDS", 0.3)
    held = adapter(settings, handler, table(), table(**OTHER))  # type: ignore[arg-type]
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    [first, second] = result.data["directories"]
    assert first["status"] == "read" and result.data["count"] == 3
    assert second["status"] == "failed" and "took more than" in second["error"]
    assert result.page.next_cursor


# Rows that do not fit


async def test_one_row_without_a_name_is_left_out(settings: Settings) -> None:
    rows = [row(1, company=" "), *[row(n) for n in range(2, 5)]]
    held = adapter(settings, socrata(rows, []), table())
    options = {"industry": "electricians", "limit": 1}
    result = await call_adapter(held, SEARCH, options)
    assert names(result) == ["Firm2 Electric LLC"]


async def test_pages_of_people_only_do_not_end_the_list(settings: Settings) -> None:
    rows = [row(n, company=None) for n in range(300)] + [row(300)]

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        start = int(params.get("offset", 0))
        records = rows[start : start + int(params["limit"])]
        result = {"records": records, "total": len(rows)}
        return httpx.Response(200, json={"success": True, "result": result})

    held = adapter(settings, handler, table(reader="ckan", sql=False))
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert names(result) == ["Firm300 Electric LLC"] and result.data["complete"] is True
    assert result.data["directories"][0]["people_left_out"] == 300


async def test_a_needed_fact_must_be_usable(settings: Settings) -> None:
    mails = ["info@firm1.example.com", "jane.doe@example.com", "none"]
    rows = [row(n, mail=mail) for n, mail in enumerate(mails)]
    held = adapter(settings, socrata(rows, []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "needs": ["email"]})
    assert [listing["email"] for listing in result.data["listings"]] == mails[:2]
    staffed = adapter(settings, socrata([row(1, staff="12")], []), table())
    for need in ("employees", "size.employees", "size"):
        options = {"industry": "electricians", "needs": [need]}
        assert (await call_adapter(staffed, SEARCH, options)).data["count"] == 1


async def test_no_empty_page_at_the_end(settings: Settings) -> None:
    held = adapter(settings, socrata([row(n) for n in range(4)], []), table())
    options: dict[str, Any] = {"industry": "electricians", "limit": 2}
    first = await call_adapter(held, SEARCH, options)
    second = await call_adapter(held, SEARCH, {**options, "cursor": first.page.next_cursor})
    assert second.data["count"] == 2 and second.page.next_cursor is None
    assert second.data["complete"] is True


async def test_a_later_page_that_came_back_empty_is_not_the_end(settings: Settings) -> None:
    good = socrata([row(n) for n in range(9)], [])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[]) if "$offset" in request.url.params else good(request)

    held = adapter(settings, handler, table())
    options: dict[str, Any] = {"industry": "electricians", "limit": 2}
    first = await call_adapter(held, SEARCH, options)
    with pytest.raises(UpstreamError, match="counts 9 rows and sent none"):
        await call_adapter(held, SEARCH, {**options, "cursor": first.page.next_cursor})


async def test_a_question_too_long_for_one_publisher_does_not_crash(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def too_long(*_: Any) -> None:
        Filter(column="x" * 9999, value="1")

    held = adapter(settings, two_hosts(set()), table(), table(**OTHER))
    monkeypatch.setattr(readers.Socrata, "_rows", too_long)
    with pytest.raises(UpstreamError, match="None of the directories"):
        await call_adapter(held, SEARCH, {"industry": "electricians"})


async def test_data_fair_goes_past_its_first_page(settings: Settings) -> None:
    rows = [row(n) for n in range(5)]

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        start = int(params.get("after", 0))
        size = int(params["size"])
        assert "Active" in params["qs"]
        reply: dict[str, Any] = {"results": rows[start : start + size]}
        # The service counts only when it is asked for the first page.
        if "after" not in params:
            reply["total"] = len(rows)
        if start + size < len(rows):
            reply["next"] = str(request.url.copy_set_param("after", str(start + size)))
        return httpx.Response(200, json=reply)

    held = adapter(settings, handler, table(reader="data_fair"))
    options: dict[str, Any] = {"industry": "electricians", "limit": 2}
    found: list[str] = []
    for _ in range(6):
        result = await call_adapter(held, SEARCH, options)
        found += names(result)
        if not result.page.next_cursor:
            break
        options["cursor"] = result.page.next_cursor
    assert found == [f"Firm{n} Electric LLC" for n in range(5)]


# Places in the publisher's own columns


async def test_new_york_also_means_manhattan(settings: Settings) -> None:
    seen: list[str] = []
    rows = [row(1, city="MANHATTAN", state="NY"), row(2, city="New York", state="NY")]
    held = adapter(settings, socrata(rows, seen), table(regions=["NY"]))
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "New York, NY"})
    assert "'MANHATTAN'" in seen[0] and "'BROOKLYN'" not in seen[0]
    assert result.data["count"] == 2


async def test_a_postal_code_reads_only_its_state(settings: Settings) -> None:
    held = adapter(settings, two_hosts(set()), table(), table(**OTHER, regions=["IL"]))
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "80202"})
    assert [item["id"] for item in result.data["directories"]] == ["ex-electricians"]
    with pytest.raises(InvalidOptions, match="No readable directory"):
        await call_adapter(held, SEARCH, {"industry": "electricians", "place": "12186"})


async def test_postal_codes_with_and_without_a_blank(settings: Settings) -> None:
    seen: list[str] = []
    rows = [row(1, zip="M8Z1J7", state="ON", city="Toronto")]
    held = adapter(settings, socrata(rows, seen), table(country="CA", regions=["ON"]))
    options = {"industry": "electricians", "place": "Toronto, ON M8Z 1J7"}
    result = await call_adapter(held, SEARCH, options)
    assert "'M8Z 1J7'" in seen[0] and "'M8Z1J7'" in seen[0]
    assert result.data["count"] == 1


async def test_a_city_inside_a_longer_text_is_searched_at_the_publisher(
    settings: Settings,
) -> None:
    seen: list[str] = []
    columns = {
        "address.city": {"source": ["place"], "pattern": r"^(.+?), [A-Z]{2} \d{5}"},
        "address.postal_code": {"source": ["place"], "pattern": r"(\d{5})$"},
    }
    rows = [row(1, place="DENVER, CO 80202"), row(2, place="NORTH DENVER, CO 80221")]
    entry = table(columns=columns, always=["name"])
    held = adapter(settings, socrata(rows, seen), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "Denver, CO"})
    assert "contains(upper(`place`::text),'DENVER')" in seen[0]
    assert names(result) == ["Firm1 Electric LLC"]
    [status] = result.data["directories"]
    assert "publisher_total" not in status and status["rows_to_check"] == 2
    assert result.page.total is None


async def test_a_column_that_cannot_be_filtered_is_checked_here(settings: Settings) -> None:
    seen: list[str] = []
    rows = [row(1), row(2, city="Boulder")]
    held = adapter(settings, socrata(rows, seen), table(not_searchable=["city"]))
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "Denver, CO"})
    assert "DENVER" not in seen[0] and names(result) == ["Firm1 Electric LLC"]
    assert result.data["directories"][0]["checked_here"] == ["city"]


async def test_a_city_in_several_states_gets_a_note(settings: Settings) -> None:
    rows = [row(1, city="Springfield", state="IL"), row(2, city="Springfield", state="MO")]
    held = adapter(settings, socrata(rows, []), table(regions=[]))
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "Springfield"})
    assert any("more than one state" in note for note in result.data["notes"])


# What an entry can say about its table


@pytest.mark.parametrize(
    ("copies", "current"),
    [
        ([("2026-02", 50)], "2026-02"),
        # A year that has only begun, and a mistake in a cell, are no whole copy.
        ([("2027", 2), ("2026", 900), ("2025", 950)], "2026"),
        ([("3026", 1), ("2027", 1), ("2026", 900), ("2025", 5000)], "2025"),
        ([("2026", 600), ("2025", 950)], "2026"),
    ],
)
async def test_only_the_newest_copy_counts(
    settings: Settings, copies: list[tuple[str, int]], current: str
) -> None:
    seen: list[str] = []
    plain = socrata([row(1, copy=current)], seen)

    def handler(request: httpx.Request) -> httpx.Response:
        if "$group" in request.url.params:
            lines = [{"newest": value, "total": str(count)} for value, count in copies]
            return httpx.Response(200, json=lines)
        return plain(request)

    held = adapter(settings, handler, table(newest="copy"))
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert f"`copy` = '{current}'" in seen[0] and result.data["count"] == 1


async def test_companies_with_many_rows_are_counted_and_listed_once(settings: Settings) -> None:
    rows = [row(number, visit=visit) for number in range(30) for visit in range(20)]
    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "count(distinct" in params["$select"]:
            return httpx.Response(200, json=[{"total": "30", "companies": "30"}])
        sizes.append(int(params["$limit"]))
        start = int(params.get("$offset", 0))
        return httpx.Response(200, json=rows[start : start + sizes[-1]])

    held = adapter(settings, handler, table(repeats=True))
    options: dict[str, Any] = {"industry": "electricians", "limit": 25}
    first = await call_adapter(held, SEARCH, options)
    assert first.data["count"] == 25 and first.data["directories"][0]["publisher_total"] == 30
    second = await call_adapter(held, SEARCH, {**options, "cursor": first.page.next_cursor})
    ids = [item["id"] for item in first.data["listings"] + second.data["listings"]]
    assert len(ids) == len(set(ids)) == 30 and second.data["complete"] is True


async def test_more_ways_to_tell_a_company_from_a_person(settings: Settings) -> None:
    seen: list[str] = []
    rows = [row(1, owner="Jane Doe"), row(2, company="Jane Doe", owner="JANE DOE")]
    entry = table(
        person_if_same=["company", "owner"], company_words={"company": ["*LLC*"], "type": "EC"}
    )
    held = adapter(settings, socrata(rows, seen), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert "upper(`company`) != upper(`owner`)" in seen[0] and "LLC" in seen[0]
    assert result.data["count"] == 1 and result.data["directories"][0]["people_left_out"] == 1


async def test_the_list_of_one_city_needs_no_city_column(settings: Settings) -> None:
    columns = {"phone": "phone"}
    entry = table(columns=columns, always=["name"], cities=["Denver"])
    held = adapter(settings, socrata([row(1)], []), entry)
    options = {"industry": "electricians", "place": "Denver, CO"}
    assert (await call_adapter(held, SEARCH, options)).data["count"] == 1
    with pytest.raises(InvalidOptions):
        await call_adapter(held, SEARCH, {**options, "place": "Boulder, CO"})


async def test_first_days_and_other_trades(settings: Settings) -> None:
    seen: list[str] = []
    entry = table(active_from="starts", only_trades=True)
    rows = [row(1, starts="2020-01-01"), row(2, starts="2999-01-01")]
    held = adapter(settings, socrata(rows, seen), entry)
    await call_adapter(held, SEARCH, {"directories": ["ex-electricians"]})
    assert "`starts` IS NULL OR `starts` <= '20" in seen[0]
    assert "`type` in('EC','PC')" in seen[0] and "PLUMB" in seen[0]


async def test_get_prefers_the_current_row(settings: Settings) -> None:
    rows = [row(7, status="Expired", city="OLD TOWN"), row(7)]
    held = adapter(settings, socrata(rows, []), table())
    result = await call_adapter(held, GET, {"id": "ex-electricians:7"})
    assert result.data["current"] is True
    assert result.data["listing"]["address"]["city"] == "DENVER"


def test_long_lists_are_cut_into_parts() -> None:
    codes = [str(number) for number in range(250)]
    node = readers.any_of([Filter(column="type", value=code) for code in codes])
    assert isinstance(node, readers.AnyOf) and len(node.parts) == 3
    assert readers.holds(node, {"type": "249"}) and not readers.holds(node, {"type": "250"})


async def test_cells_can_be_padded_cleaned_and_put_in_an_address(settings: Settings) -> None:
    columns = {
        "address.city": "city",
        "address.postal_code": {"source": ["zip"], "pad": 5},
        "facts.note": {"source": ["note"], "html": True},
        "source_url": {"source": ["number"], "template": "https://data.example.com/firm/{}"},
    }
    seen: list[str] = []
    given = row(1, zip="2139", note="<p>Open &amp; insured</p>")
    entry = table(columns=columns, regions=["MA"])
    held = adapter(settings, socrata([given], seen), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "02139"})
    [listing] = result.data["listings"]
    assert "'2139'" in seen[0]
    assert listing["address"]["postal_code"] == "02139"
    assert listing["facts"]["note"] == "Open & insured"
    assert listing["source_url"] == "https://data.example.com/firm/1"


# Files


def packed(name: str, content: bytes) -> bytes:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as archive:
        archive.writestr(name, content)
    return held.getvalue()


async def test_files_in_a_zip_and_in_excel(settings: Settings) -> None:
    given = row(1, street="1 Main St", phone="", mail="", staff="7")
    book = Workbook()
    book.active.append(["Example list of electricians"])
    book.active.append(list(given))
    book.active.append(list(given.values()))
    excel = io.BytesIO()
    book.save(excel)
    text = f"{','.join(given)}\n{','.join(given.values())}\n".encode()
    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/list",
        file_host="files.example.com",
    )
    for content in (text, packed("list.csv", text), excel.getvalue()):

        def handler(request: httpx.Request, content: bytes = content) -> httpx.Response:
            if request.url.host == "data.example.com":
                return httpx.Response(302, headers={"location": "https://files.example.com/list"})
            return httpx.Response(200, content=content)

        result = await call_adapter(
            adapter(settings, handler, entry), SEARCH, {"industry": "electricians"}
        )
        assert names(result) == ["Firm1 Electric LLC"]
        assert result.data["listings"][0]["size"] == {"employees": 7}
    for wrong in (b"PK\x03\x04 broken", packed("notes.pdf", b"x")):
        held = adapter(settings, lambda _, wrong=wrong: httpx.Response(200, content=wrong), entry)
        with pytest.raises(UpstreamError):
            await call_adapter(held, SEARCH, {"industry": "electricians"})


# More kinds of web pages


async def test_parameters_join_the_ones_in_the_address(settings: Settings) -> None:
    asked: list[str] = []
    entry = cards(base="https://movers.example.com/members?view=list")
    held = adapter(settings, member_site(asked), entry)
    await call_adapter(held, SEARCH, {"industry": "movers", "query": "alpha"})
    assert "view=list" in asked[0] and "q=alpha" in asked[0]


async def test_a_site_that_lists_only_by_trade_is_read_trade_by_trade(settings: Settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params.get("kind", ""))
        return page(*MEMBERS[int(asked[-1]) - 1 : int(asked[-1])]) if asked[-1] else page()

    trades = {
        "484210": {"words": ["movers"], "where": {"kind": "1"}},
        "493110": {"words": ["storage companies"], "where": {"kind": "2"}},
    }
    pages = {"rows": "div.card", "frame": "div.list"}
    entry = cards(industries=trades, pages=pages, only_trades=True)
    result = await call_adapter(
        adapter(settings, handler, entry), SEARCH, {"directories": ["ex-movers"]}
    )
    assert asked == ["1", "2"] and names(result) == ["Alpha Moving", "Bravo Van Lines"]


async def test_a_list_behind_a_form(settings: Settings) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        sent.append(request.content.decode())
        return page(*MEMBERS[:1])

    pages = {
        "rows": "div.card",
        "frame": "div.list",
        "send": "form",
        "filters": {"query": {"param": "q"}},
    }
    held = adapter(settings, handler, cards(pages=pages))
    result = await call_adapter(held, SEARCH, {"industry": "movers", "query": "alpha"})
    assert sent == ["q=alpha"] and names(result) == ["Alpha Moving"]


async def test_json_in_a_script_of_the_page(settings: Settings) -> None:
    members = [{"id": 1, "name": "Alpha Moving"}, {"id": 2, "name": "Bravo Movers"}]
    reply = json.dumps({"props": json.dumps({"members": json.dumps(members)})})

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html=f'<script id="data">{reply}</script><p>2 members</p>')

    entry = cards(
        reader="json_list",
        key_column="id",
        name_column="name",
        columns={},
        pages={"rows": "props.members", "script": "script#data", "total": r"text:(\d+) members"},
    )
    held = adapter(settings, handler, entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert names(result) == ["Alpha Moving", "Bravo Movers"]
    assert result.data["directories"][0]["publisher_total"] == 2
    lost = adapter(settings, lambda _: httpx.Response(200, html="<p>moved</p>"), entry)
    with pytest.raises(UpstreamError, match="without its company list"):
        await call_adapter(lost, SEARCH, {"industry": "movers"})


async def test_a_card_with_lines_and_a_last_day(settings: Settings) -> None:
    def card(number: int, name: str, until: str) -> str:
        return (
            f'<div class="card"><h3>{name}</h3><a href="/member/{number}">More</a>'
            f'<p class="where">1 Main St<br>Denver, CO 80202</p><i>{until}</i></div>'
        )

    body = card(1, "Alpha Moving", "12/31/2999") + card(2, "Old Movers", "12/31/2001")
    entry = cards(
        columns={"address.city": {"source": [".where@lines"], "pattern": r"\| ([^|,]+),"}},
        pages={"rows": "div.card", "frame": "div.card"},
        active_until={"source": ["i"], "date": "%m/%d/%Y"},
    )
    held = adapter(settings, lambda _: httpx.Response(200, html=body), entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert names(result) == ["Alpha Moving"]
    assert result.data["listings"][0]["address"]["city"] == "Denver"
    assert sum(result.data["directories"][0]["left_out"].values()) == 1


def test_no_shipped_entry_has_a_date_that_the_publisher_cannot_compare() -> None:
    for entry in directories().values():
        for column in (entry.active_until, entry.active_from):
            if column and column.date and entry.reader in entries.SQL_READERS:
                node = readers.NotEnded("ends", column.date, date(2026, 6, 9))
                assert readers.day_sql(node, "ends", "substr", "length")


APRICOT_ROW = (
    "{c1:[{fft:0, v:''}],c2:[{fft:9, v:'%s'},{fft:2, v:'https://firm%d.example.com'}],"
    "c3:[{fft:4, v:'%s'},{fft:23, v:'(555) 555-01%02d'}],c4:[{sft:11, v:'A Person'}],f1:[7]}"
)


def apricot(*members: tuple[str, str], count: int | None = None) -> Handler:
    """A member directory page of Wild Apricot and the script object that it loads."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/directory":
            return httpx.Response(200, text="MemberDirectoryListRenderer.FormId = '55';")
        if request.url.path == "/Sys/PublicProfile/2/55":
            page = "<div id='f1'><div class='fieldBody'>Bo's Trees</div></div>"
            return httpx.Response(200, text=page + "<p class='city'>Mesa</p>")
        assert request.method == "POST" and request.content == b"formId=55"
        given = enumerate(members, 1)
        rows = ",".join(APRICOT_ROW % (name, n, trade, n) for n, (name, trade) in given)
        numbers = ",".join(str(n + 1) for n in range(len(members)))
        text = f"{{members:[[{rows}],[{numbers}]],layout:{{c1:{{v:true,h:''}}}}}}"
        total = len(members) if count is None else count
        return httpx.Response(
            200, text="while(1); " + json.dumps({"TotalCount": total, "JsonStructure": text})
        )

    return handler


def apricot_entry() -> dict[str, Any]:
    entry = cards(
        preset="wild_apricot",
        country="US",
        base="https://movers.example.com/directory",
        industries={
            "561730": {"words": ["landscapers"], "where": {"type.4": "*Trees & Lawns"}},
            "238320": {"words": ["painters"], "where": {"type.4": "*Painting"}},
        },
        item={
            "url": "https://movers.example.com/Sys/PublicProfile/{key}/55",
            "columns": {"name": "#f1 .fieldBody", "address.city": ".city"},
        },
    )
    for name in ("reader", "key_column", "name_column", "columns", "pages"):
        del entry[name]
    return entry


async def test_wild_apricot_preset(settings: Settings) -> None:
    trees = "Roofing, Trees &amp; Lawns"
    members = (("", trees), (r"Bo\'s Trees", trees), (r"Paint \u0026 Co", "Painting"))
    site = adapter(settings, apricot(*members), apricot_entry())
    found = await call_adapter(site, SEARCH, {"directories": ["ex-movers"]})
    assert names(found) == ["Bo's Trees", "Paint & Co"]
    first = found.data["listings"][0]
    assert first["industries"] == [{"naics": "561730", "words": "landscapers"}]
    assert first["phone"] == "+15555550102" and first["domain"] == "firm2.example.com"
    assert "A Person" not in json.dumps(found.data)
    one = await call_adapter(site, SEARCH, {"industry": "painters"})
    # The whole list is one reply, so the trade is counted, not only checked.
    assert names(one) == ["Paint & Co"] and one.data["directories"][0]["publisher_total"] == 1
    held = await call_adapter(site, GET, {"id": "ex-movers:2"})
    assert held.data["listing"]["address"] == {"city": "Mesa"}


async def test_a_wild_apricot_list_that_is_not_whole_raises(settings: Settings) -> None:
    site = adapter(settings, apricot(("Bo Trees", "Painting"), count=9), apricot_entry())
    with pytest.raises(UpstreamError, match="counts 9 members and sent 1"):
        await call_adapter(site, SEARCH, {"directories": ["ex-movers"]})


async def test_trades_on_the_cards_of_several_pages(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        at = int(request.url.params.get("page", 1))
        rows = [
            {"id": at * 10 + n, "title": f"Firm {at}{n}", "tags": [{"name": tag}, {"name": "x"}]}
            for n, tag in enumerate(("Movers &amp; Storage", "Painters"))
        ]
        return httpx.Response(200, json=rows if at < 3 else [])

    entry = cards(
        reader="json_list",
        key_column="id",
        name_column="title",
        columns={},
        industries={"484210": {"words": ["movers"], "where": {"tags.*.name": "Movers & Storage"}}},
        pages={"next": "page", "size": 2, "trades_on_row": True},
    )
    found = await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "movers"})
    assert names(found) == ["Firm 10", "Firm 20"] and found.data["complete"]
    report = found.data["directories"][0]
    assert report["checked_here"] == ["industry"] and report["left_out"] == {"another trade": 2}


HEADER = ("number", "company", "city", "type", "status", "until", "truck")


def lines(*given: tuple[str, ...]) -> str:
    return "".join(",".join(line) + "\n" for line in given)


async def test_several_files_without_a_header_and_with_many_rows(settings: Settings) -> None:
    files = {
        "/a.csv": lines(
            ("1", "Alpha Electric", "Denver", "EC", "Active", "2001-01-01", "T0"),
            ("1", "Alpha Electric", "Denver", "EC", "Active", "2999-01-01", "T1"),
            ("1", "Alpha Electric", "Denver", "EC", "Active", "2999-01-01", "T2", "one more cell"),
            ("2", "", "Denver", "EC", "Active", "2999-01-01"),
        ),
        "/b.csv": lines(
            ("2", "", "Denver", "EC", "Active", "2999-01-01", "T3"),
            ("3", "Beta Electric", "Boulder", "EC", "Active", "2999-01-01", "T4"),
        ),
    }
    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/a.csv",
        more_files=["https://data.example.com/b.csv"],
        header=HEADER,
        repeats=True,
        active_until="until",
        columns={"address.city": "city", "size.trucks": "@rows", "facts.trucks": "truck"},
    )
    held = adapter(settings, lambda r: httpx.Response(200, text=files[r.url.path]), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert names(result) == ["Alpha Electric", "Beta Electric"]
    first = result.data["listings"][0]
    assert first["size"] == {"trucks": 2} and first["facts"] == {"trucks": ["T1", "T2"]}
    report = result.data["directories"][0]
    assert report["publisher_total"] == 2 and report["people_left_out"] == 1
    # The first file is the source, because its page says which list this is.
    assert result.source_urls == ["https://data.example.com/a.csv"]
    # The ended row stays out here too.
    one = await call_adapter(held, GET, {"id": first["id"]})
    assert one.data["listing"]["size"] == {"trucks": 2} and one.data["current"] is True


@pytest.mark.parametrize(
    "reply", ["<html>Blocked</html>", "{}", "[]", '{"error": "x"}', "", "no table here\n" * 9]
)
async def test_a_block_page_in_place_of_a_file_is_not_an_empty_list(
    settings: Settings, reply: str
) -> None:
    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/a.csv",
        header=HEADER,
        columns={"address.city": "city"},
    )
    held = adapter(settings, lambda _: httpx.Response(200, text=reply), entry)
    with pytest.raises(UpstreamError):
        await call_adapter(held, SEARCH, {"industry": "electricians"})


async def test_one_company_with_many_old_rows_is_current(settings: Settings) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params["$where"]
        seen.append(where)
        old = [row(1, until="2001-01-01") for _ in range(50)]
        return httpx.Response(200, json=[row(1, until="2999-01-01")] if "`until`" in where else old)

    entry = table(repeats=True, active_until="until")
    held = adapter(settings, handler, entry)
    one = await call_adapter(held, GET, {"id": "ex-electricians:1"})
    assert one.data["current"] is True and len(seen) == 1


async def test_quotes_and_wildcards_in_a_question_stay_text(settings: Settings) -> None:
    seen: list[str] = []
    held = adapter(settings, socrata([], seen), table(columns={"address.city": "city"}))
    options = {"industry": "electricians", "place": "O'Fallon", "query": "a' OR 1=1 -- %"}
    await call_adapter(held, SEARCH, options)
    where = re.sub(r"'(?:[^']|'')*'", "?", seen[0])
    assert "'" not in where and "1=1" not in where and "--" not in where


async def test_a_blank_after_the_trade_does_not_hide_it(settings: Settings) -> None:
    held = adapter(settings, socrata([row(1, type="EC ")], []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    [listing] = result.data["listings"]
    assert listing["industries"] == [{"naics": "238210", "words": "electricians"}]


async def test_a_row_knows_which_part_of_the_list_it_is_from(settings: Settings) -> None:
    pages = {
        "rows": "div.card",
        "frame": "div.list",
        "each": {"region": {"CO": "colorado", "UT": "utah"}},
    }
    key = [{"source": ["a@href"], "pattern": r"/member/(\d+)"}, "each.region"]
    entry = cards(
        base="https://movers.example.com/top-{region}-movers",
        pages=pages,
        key_column=key,
        columns={"facts.worked_in": "each.region"},
    )
    held = adapter(settings, lambda _: page(*MEMBERS[:1]), entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert [listing["id"] for listing in result.data["listings"]] == [
        "ex-movers:1|CO",
        "ex-movers:1|UT",
    ]
    assert result.data["listings"][1]["facts"] == {"worked_in": "UT"}


@pytest.mark.parametrize(
    "entry",
    [
        table(more_files=["https://data.example.com/b.csv"]),
        table(columns={"size.trucks": "@rows"}, repeats=True),
        table(reader="table_file", dataset=None, header=["number", "company"]),
        table(reader="table_file", dataset=None, more_files=["https://other.example.com/b.csv"]),
        cards(columns={"facts.part": "each.region"}),
        cards(repeats=True),
    ],
)
def test_file_settings_on_the_wrong_entry_are_refused(entry: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Directory.model_validate(entry)


async def test_a_list_that_only_shares_the_code_says_so(settings: Settings) -> None:
    trades = {"561720": {"words": ["residential cleaning"]}}
    held = adapter(settings, member_site([]), cards(industries=trades))
    asked = {"industry": "commercial cleaning"}
    result = await call_adapter(held, SEARCH, asked)
    assert "Check" in result.data["directories"][0]["trade_fit"]
    found = await call_adapter(held, FIND, asked | {"status": "readable"})
    assert "Check" in found.data["directories"][0]["fit"]


async def test_text_dates_can_mark_a_current_row(settings: Settings) -> None:
    seen: list[str] = []
    entry = table(active_words={"updated": ["*-25", "*-26"]})
    held = adapter(settings, socrata([row(1, updated="09-AUG-26")], seen), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert result.data["count"] == 1
    assert "contains(upper(`updated`),upper('-25'))" in seen[0]


async def test_a_slow_count_does_not_lose_the_rows(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_: Any) -> dict[str, Any]:
        await asyncio.sleep(60)
        return {}

    monkeypatch.setattr(readers, "_COUNT_SECONDS", 0.01)
    monkeypatch.setattr(readers.Socrata, "_line", never)
    held = adapter(settings, socrata([row(1)], []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert result.data["count"] == 1
    assert "publisher_total" not in result.data["directories"][0]
    empty = adapter(settings, socrata([], []), table())
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(empty, SEARCH, {"industry": "electricians"})


# PDF tables


def pdf_file(*pages: list[tuple[float, float, str]], boxes: str = "") -> bytes:
    """A PDF with these texts at these places, and drawn lines when asked."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", ""]
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    kids = []
    for texts in pages:
        body = boxes + "".join(f"BT /F1 9 Tf {x} {y} Td ({text}) Tj ET\n" for x, y, text in texts)
        objects.append(f"<< /Length {len(body)} >>\nstream\n{body}\nendstream")
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Resources << /Font << /F1 3 0 R "
            f">> >> /Contents {len(objects)} 0 R >>"
        )
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    text, places = "%PDF-1.4\n", []
    for number, held in enumerate(objects, 1):
        places.append(len(text))
        text += f"{number} 0 obj\n{held}\nendobj\n"
    table_of_places = "".join(f"{at:010} 00000 n \n" for at in places)
    start = len(text)
    text += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n{table_of_places}"
    size = len(objects) + 1
    return (text + f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF").encode()


# The names stand in the middle of wide columns, over two lines, as in the rosters of states.
PDF_NAMES = [
    *[(250.0, 760.0, "LICENSED DEALERS"), (42.0, 730.0, "LICENSE"), (42.0, 720.0, "NUMBER")],
    *[(150.0, 725.0, "NAME"), (290.0, 725.0, "CITY"), (390.0, 725.0, "PHONE")],
]


def pdf_row(y: float, number: int, name: str, city: str = "Denver") -> list[tuple[Any, ...]]:
    phone = f"303-555-01{number:02}"
    return [(40, y, str(number)), (90, y, name), (280, y, city), (380, y, phone)]


def pdf_entry(**changes: Any) -> dict[str, Any]:
    plan = {"columns": ["LICENSE NUMBER", "NAME", "CITY", "PHONE"], **changes}
    return table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/roster.pdf",
        industries={"441110": {"words": ["car dealers"]}},
        key_column="LICENSE NUMBER",
        name_column="NAME",
        columns={"address.city": "CITY", "phone": "PHONE"},
        active=[],
        companies_only=[],
        pdf=plan,
    )


async def read_pdf(settings: Settings, content: bytes, entry: dict[str, Any]) -> AdapterResult:
    held = adapter(settings, lambda _: httpx.Response(200, content=content), entry)
    return await call_adapter(held, SEARCH, {"industry": "car dealers", "limit": 100})


def pdf_shown(result: AdapterResult) -> list[tuple[str, str, str, str]]:
    return [
        (x["license"]["number"] if "license" in x else x["id"], x["name"], x["address"]["city"], p)
        for x in result.data["listings"]
        for p in [x["phone"]]
    ]


async def test_a_pdf_table_over_two_pages(settings: Settings) -> None:
    one = [*PDF_NAMES, *pdf_row(700, 1, "Alpha Motors LLC"), *pdf_row(688, 2, "Beta Cars Inc")]
    two = [*PDF_NAMES, *pdf_row(700, 3, "Gamma Autos", "Boulder"), (280, 30, "Page 2 of 2")]
    result = await read_pdf(settings, pdf_file(one, two), pdf_entry())
    assert pdf_shown(result) == [
        ("ex-electricians:1", "Alpha Motors LLC", "Denver", "+13035550101"),
        ("ex-electricians:2", "Beta Cars Inc", "Denver", "+13035550102"),
        ("ex-electricians:3", "Gamma Autos", "Boulder", "+13035550103"),
    ]
    assert result.data["complete"] and result.data["directories"][0]["publisher_total"] == 3


@pytest.mark.parametrize(
    ("wrap", "above", "below"), [("below", 0, 1), ("around", 0.5, 0.5), ("above", 1, 0)]
)
async def test_cells_of_a_pdf_that_go_over_two_lines(
    settings: Settings, wrap: str, above: float, below: float
) -> None:
    rows: list[tuple[Any, ...]] = []
    for number in range(1, 5):
        y = 700 - 25 * number
        long = [(90, y + 10 * above, f"Long Name {number}"), (90, y - 10 * below, "Motors LLC")]
        plain = pdf_row(y, number, "")
        rows += [cell for cell in plain if cell[2]] + (long if number % 2 else [(90, y, "Cars")])
    content = pdf_file([*PDF_NAMES, *rows])
    result = await read_pdf(settings, content, pdf_entry(wrap=wrap))
    wanted = ["Long Name 1 Motors LLC", "Cars", "Long Name 3 Motors LLC", "Cars"]
    assert names(result) == wanted
    # Nobody guesses where the other lines belong.
    with pytest.raises(UpstreamError, match="wrap"):
        await read_pdf(settings, content, pdf_entry())
    # Drawn lines between the rows say it.
    heights = [687.5 - 25 * n + 5 * (above - below) for n in range(5)]
    drawn = "".join(f"30 {y} m 500 {y} l S\n" for y in heights)
    result = await read_pdf(settings, pdf_file([*PDF_NAMES, *rows], boxes=drawn), pdf_entry())
    assert names(result) == wanted


async def test_one_text_of_a_pdf_can_fill_two_cells(settings: Settings) -> None:
    """Some programs draw a whole row as one text with blanks between the cells."""
    header = [(40.0, 725.0, "NUMBER"), (90.0, 725.0, "NAME"), (280.0, 725.0, "CITY")]
    rows = [(72.0, 700.0 - 12 * n, f"{n} Firm{n} Motors") for n in range(1, 9)]
    rows += [(280.0, 700.0 - 12 * n, "Denver") for n in range(1, 9)]
    entry = pdf_entry(columns=["NUMBER", "NAME", "CITY"])
    entry |= {"key_column": "NUMBER", "columns": {"address.city": "CITY"}}
    result = await read_pdf(settings, pdf_file([*header, *rows]), entry)
    assert names(result) == [f"Firm{n} Motors" for n in range(1, 9)]


PDF_ROWS = [cell for n in range(1, 9) for cell in pdf_row(700 - 12 * n, n, f"Firm{n} Motors")]


@pytest.mark.parametrize(
    "content",
    [
        b"<html>Blocked</html>",
        b"{}",
        b"[]",
        b"",
        b"%PDF-1.4 broken",
        pdf_file([]),
        pdf_file([(40, 700, "This page was moved")]),
        # Another name, one more column, a column at another place and no rows.
        pdf_file([*PDF_NAMES[:-1], (390.0, 725.0, "FAX"), *PDF_ROWS]),
        pdf_file([*PDF_NAMES, (500.0, 725.0, "COUNTY"), *PDF_ROWS]),
        pdf_file([*PDF_NAMES]),
    ],
)
async def test_a_pdf_that_changed_raises(settings: Settings, content: bytes) -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await read_pdf(settings, content, pdf_entry())


async def test_shifted_cells_of_a_pdf_raise(settings: Settings) -> None:
    edges = {"LICENSE NUMBER": 30.0, "NAME": 85.0, "CITY": 270.0, "PHONE": 370.0}
    content = pdf_file([*PDF_NAMES, *PDF_ROWS])
    assert names(await read_pdf(settings, content, pdf_entry(columns=edges)))[0] == "Firm1 Motors"
    # The phones begin left of this edge, so they would end up with the cities.
    with pytest.raises(UpstreamError, match="under another name"):
        await read_pdf(settings, content, pdf_entry(columns={**edges, "PHONE": 394.0}))
    with pytest.raises(UpstreamError, match="another place"):
        wrong = {**edges, "CITY": 330.0}
        await read_pdf(settings, content, pdf_entry(columns=wrong))


async def test_the_lines_of_a_pdf_cell_can_stay_apart(settings: Settings) -> None:
    rows = [cell for n in (1, 2) for cell in pdf_row(700 - 30 * n, n, f"Firm{n}", "1 Main St")]
    rows += [(280, 690 - 30 * n, "Denver, CO 80202") for n in (1, 2)]
    entry = pdf_entry(wrap="below")
    entry["columns"] = {
        "address.street": {"source": ["CITY@lines"], "pattern": r"^(.*?) \|"},
        "address.city": {"source": ["CITY@lines"], "pattern": r"\| (.*?),"},
    }
    result = await read_pdf(settings, pdf_file([*PDF_NAMES, *rows]), entry)
    address = result.data["listings"][1]["address"]
    assert (address["street"], address["city"]) == ("1 Main St", "Denver")


async def test_a_name_on_two_lines_of_a_pdf_cell_stays_whole(settings: Settings) -> None:
    rows = [cell for n in (1, 2) for cell in pdf_row(700 - 40 * n, n, f"Firm{n}", f"Shop{n} and")]
    rows += [(280, 650, "Sons LLC"), (280, 640, "1 Main St"), (280, 630, "Denver, CO 80202")]
    rows += [(280, 610, "2 Main St"), (280, 600, "Denver, CO 80202")]
    entry = pdf_entry(wrap="below")
    entry["name_column"] = {
        "source": ["CITY@lines"],
        "pattern": r"^(.+?)(?: \| [^|]+ \| [^|]+)?$",
    }
    entry["columns"] = {
        "address.street": {"source": ["CITY@lines"], "pattern": r"\| ([^|]+) \| [^|]+, CO"},
        "address.city": {"source": ["CITY@lines"], "pattern": r"\| ([^|,]+), CO"},
    }
    result = await read_pdf(settings, pdf_file([*PDF_NAMES, *rows]), entry)
    assert [(x["name"], x["address"]["street"]) for x in result.data["listings"]] == [
        ("Shop1 and Sons LLC", "1 Main St"),
        ("Shop2 and", "2 Main St"),
    ]


async def test_a_pdf_with_cards_side_by_side(settings: Settings) -> None:
    def card(x: float, y: float, name: str, phone: str = "") -> list[tuple[float, float, str]]:
        texts = ["Hamilton Type: WELL", *name.split("/"), *([f"Phone: {phone}"] if phone else [])]
        texts.append("Westfield, IN 46074")
        return [(x, y - 11 * n, text) for n, text in enumerate(texts)]

    fields = {
        "type": r"Type: (\w+)",
        "name": r"^[^|]*\| (.*?) \| (?:Phone|Westfield)",
        "phone": r"Phone: ([^|]*) \|",
        "city": r"\| ([^|]*), [A-Z]{2} \d{5}$",
    }
    entry = pdf_entry() | {
        "pdf": {"cards": [40, 300], "starts_with": "Type:", "fields": fields},
        "key_column": "name",
        "name_column": "name",
        "columns": {"address.city": "city", "phone": "phone"},
    }
    texts = [(40.0, 760.0, "Licensed well drillers in Hamilton"), (40.0, 40.0, "Page 1")]
    texts += card(40, 720, "Alpha Wells/and Pumps LLC", "317-555-0101")
    texts += card(300, 720, "Beta Drilling", "317-555-0102") + card(40, 640, "Gamma Pumps")
    result = await read_pdf(settings, pdf_file(texts), entry)
    assert [(x["name"], x.get("phone"), x["address"]["city"]) for x in result.data["listings"]] == [
        ("Alpha Wells and Pumps LLC", "+13175550101", "Westfield"),
        ("Gamma Pumps", None, "Westfield"),
        ("Beta Drilling", "+13175550102", "Westfield"),
    ]
    for changed in ("Kind: WELL", "Type: "):
        other = [(x, y, text.replace("Type: WELL", changed)) for x, y, text in texts]
        with pytest.raises(UpstreamError, match="no card"):
            await read_pdf(settings, pdf_file(other), entry)


# Files that move, and old Excel files


async def test_the_newest_file_is_found_on_its_page(settings: Settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path == "/files":
            links = ("list-12312025.csv", "list-07012026.csv", "/other/list-01022026.csv", "x.pdf")
            return httpx.Response(200, html="".join(f'<a href="{link}">x</a>' for link in links))
        return httpx.Response(200, text=lines(HEADER, ("1", "Alpha Electric", "Denver", "EC")))

    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/files",
        newest_file={"link": r"list-(\d{8})\.csv$", "date": "%m%d%Y"},
        columns={"address.city": "city"},
        active=[],
    )
    result = await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})
    assert names(result) == ["Alpha Electric"]
    assert asked == ["/files", "/list-07012026.csv"]
    assert result.source_urls == ["https://data.example.com/list-07012026.csv"]
    gone = adapter(settings, lambda _: httpx.Response(200, html="<p>Moved</p>"), entry)
    with pytest.raises(UpstreamError, match="links to no file"):
        await call_adapter(gone, SEARCH, {"industry": "238210"})
    away = '<a href="https://other.example.com/list-07012026.csv">x</a>'
    other = adapter(settings, lambda _: httpx.Response(200, html=away), entry)
    with pytest.raises(UpstreamError, match=r"other\.example\.com"):
        await call_adapter(other, SEARCH, {"industry": "238210"})


async def test_links_by_their_words_and_several_latest_files(settings: Settings) -> None:
    asked: list[str] = []
    page = """<a href="/media/1/download">Installers</a><a href="/media/2/download"> Pumpers </a>
        <a href="/m_12_25.csv">x</a><a href="/m_02_26.csv">x</a><a href="/m_01_26.csv">x</a>"""

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path == "/files":
            return httpx.Response(200, html=page)
        firm = (str(len(asked)), f"Firm{len(asked)} Electric", "Denver", "EC")
        return httpx.Response(200, text=lines(HEADER, firm))

    async def read(**link: Any) -> list[str]:
        asked.clear()
        held = table(
            reader="table_file",
            dataset=None,
            base="https://data.example.com/files",
            newest_file=link,
            columns={"address.city": "city"},
            active=[],
        )
        await call_adapter(adapter(settings, handler, held), SEARCH, {"industry": "238210"})
        return asked[1:]

    assert await read(link=r"/media/\d+/download$", text="^Pumpers$") == ["/media/2/download"]
    months = {"link": r"/m_(\d\d_\d\d)\.csv$", "date": "%m_%y"}
    assert await read(**months, count=2) == ["/m_02_26.csv", "/m_01_26.csv"]
    with pytest.raises(ValidationError, match="count needs a date"):
        await read(link="a", count=2)


def old_excel(*sheets: list[list[str | float]]) -> bytes:
    """A small workbook as Excel 5 wrote it, with the zero byte that some programs add."""

    def record(kind: int, body: bytes) -> bytes:
        return struct.pack("<HH", kind, len(body)) + body

    begin, end = record(0x0809, struct.pack("<HHHH", 0x0500, 5, 0, 0)), record(0x000A, b"")
    parts = []
    for rows in sheets:
        cells = b""
        for y, line in enumerate(rows):
            for x, value in enumerate(line):
                place = struct.pack("<HHH", y, x, 0)
                if isinstance(value, str):
                    text = value.encode("cp1252") + b"\0"
                    cells += record(0x0204, place + struct.pack("<H", len(text)) + text)
                else:
                    cells += record(0x0203, place + struct.pack("<d", value))
        parts.append(begin + cells + end)
    style = record(0x00E0, bytes(16))
    head = len(begin) + len(style) + len(end) + len(sheets) * (4 + 7 + 1)
    named = b""
    for n in range(len(sheets)):
        at = head + sum(map(len, parts[:n]))
        named += record(0x0085, struct.pack("<IBBB", at, 0, 0, 1) + bytes([65 + n]))
    book = (begin + style + named + end + b"".join(parts)).ljust(4096, b"\0")
    book += bytes(-len(book) % 512)
    size = len(book) // 512
    top = struct.pack("<HHHHH6x", 0x3E, 3, 0xFFFE, 9, 6)
    top += struct.pack("<9I", 0, 1, 1, 0, 4096, 0xFFFFFFFE, 0, 0xFFFFFFFE, 0)
    top = readers._OLD_OFFICE + bytes(16) + top + struct.pack("<109I", 0, *[0xFFFFFFFF] * 108)
    links = [0xFFFFFFFD, 0xFFFFFFFE, *range(3, size + 2), 0xFFFFFFFE]
    folder = b""
    for name, kind, first, length in (("Root Entry", 5, 0xFFFFFFFE, 0), ("Book", 2, 2, len(book))):
        plain = (name + "\0").encode("utf-16-le")
        folder += plain.ljust(64, b"\0") + struct.pack("<HB", len(plain), kind)
        folder += bytes(49) + struct.pack("<III", first, length, 0)
    table_of_links = struct.pack("<128I", *links, *[0xFFFFFFFF] * (128 - len(links)))
    return top + table_of_links + folder.ljust(512, b"\0") + book


async def test_old_excel_files(settings: Settings) -> None:
    first = [["number", "company", "city", "type"], [1.0, "Alpha Électrique", "Denver", "EC"]]
    second = [["number", "company", "city", "type"], [2.5, "Beta Electric", "Boulder", "EC"]]
    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/a.xls",
        columns={"address.city": "city"},
        active=[],
    )

    async def ids(content: bytes, **changes: Any) -> list[str]:
        held = adapter(settings, lambda _: httpx.Response(200, content=content), entry | changes)
        found = await call_adapter(held, SEARCH, {"industry": "electricians"})
        return [f"{x['id']} {x['name']}" for x in found.data["listings"]]

    book = old_excel(first, second)
    assert await ids(book) == ["ex-electricians:1 Alpha Électrique"]
    assert (await ids(book, every_sheet=True))[1] == "ex-electricians:2.5 Beta Electric"
    assert await ids(book, sheet="B") == ["ex-electricians:2.5 Beta Electric"]
    with pytest.raises(UpstreamError, match="no longer has the sheet 'C'. It has A, B"):
        await ids(book, sheet="C")
    with pytest.raises(UpstreamError):
        await ids(book[:1500])


# ArcGIS


def arcgis(rows: list[dict[str, Any]], seen: list[str], **layer: Any) -> Handler:
    fields = [
        *({"name": n, "type": "esriFieldTypeString"} for n in ("company", "city", "state", "type")),
        *({"name": n, "type": "esriFieldTypeInteger"} for n in ("number", "zip")),
        {"name": "until", "type": "esriFieldTypeDate"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if not request.url.path.endswith("/query"):
            return httpx.Response(200, json={"fields": fields, "maxRecordCount": 2} | layer)
        if params.get("returnCountOnly"):
            people = 0 if "company IS NOT NULL" in params["where"] else 3
            return httpx.Response(200, json={"count": len(rows) + people})
        seen.append(params["where"])
        start, size = int(params["resultOffset"]), int(params["resultRecordCount"])
        found = [{"attributes": held} for held in rows[start : start + size]]
        return httpx.Response(200, json={"features": found})

    return handler


def arcgis_entry(**changes: Any) -> dict[str, Any]:
    columns = {"address.city": "city", "address.region": "state", "address.postal_code": "zip"}
    return table(
        reader="arcgis",
        base="https://data.example.com/arcgis/rest/services/Firms/FeatureServer",
        dataset="0",
        columns=columns | {"license.expires": "until"},
        active=[],
        active_until="until",
        **changes,
    )


async def test_arcgis_layers(settings: Settings) -> None:
    seen: list[str] = []
    rows = [row(n) | {"number": n, "zip": 80202, "until": 4_102_444_800_000} for n in range(1, 6)]
    held = adapter(settings, arcgis(rows, seen), arcgis_entry())
    options = {"industry": "electricians", "place": "O'Fallon, CO 80202", "query": "100%"}
    result = await call_adapter(held, SEARCH, options)
    # The service gives two rows at once, whatever is asked for.
    assert result.data["count"] == 5 and len(seen) == 3
    assert "UPPER(city) IN ('O''FALLON')" in seen[0] and "type = 'EC'" in seen[0]
    assert "CAST(zip AS VARCHAR(30)) LIKE '80202%'" in seen[0] and "LIKE '%100%'" in seen[0]
    assert re.search(r"until >= DATE '\d{4}-\d\d-\d\d'", seen[0])
    found = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert found.data["count"] == 5 and found.data["complete"]
    report = found.data["directories"][0]
    assert (report["publisher_total"], report["people_left_out"]) == (5, 3)
    assert found.data["listings"][0]["license"] == {"expires": "2100-01-01"}
    seen.clear()
    await call_adapter(held, GET, {"id": "ex-electricians:1"})
    assert seen == ["(number = 1)"]


@pytest.mark.parametrize(
    "layer",
    [{"error": {"code": 499, "message": "Token Required"}}, {"fields": []}, {"fields": [{}]}],
)
async def test_an_arcgis_mistake_raises(settings: Settings, layer: dict[str, Any]) -> None:
    held = adapter(settings, arcgis([row(1)], [], **layer), arcgis_entry())
    with pytest.raises(UpstreamError):
        await call_adapter(held, SEARCH, {"industry": "electricians"})


# Values in a cell


async def test_a_cell_with_several_codes_and_the_end_of_a_name(settings: Settings) -> None:
    services = {"source": ["codes"], "split": " ", "values": {"RBC": "Homes", "ROC": "Roofs"}}
    words = {"company": ["* LLC$", "* CO$"]}
    entry = table(columns={"services": services}, companies_only=[], company_words=words)
    entry |= {"always": ["name"], "not_words": {"company": "* AUDIT CO$"}}
    people = [row(2, company="Pat Cooper"), row(3, company="Pat Texaco")]
    rows = [row(1, company="Alpha Co", codes="RBC ROC "), *people]
    seen: list[str] = []
    result = await call_adapter(
        adapter(settings, socrata(rows, seen), entry), SEARCH, {"industry": "electricians"}
    )
    [listing] = result.data["listings"]
    assert listing["name"] == "Alpha Co" and listing["services"] == ["Homes", "Roofs"]
    assert "upper(`company`) like '% CO'" in seen[0]
    assert "(`company` IS NULL OR (NOT (upper(`company`) like '% AUDIT CO')))" in seen[0]
    current = readers.table_parts(Directory.model_validate(entry), readers.Question())["active"]
    kept = [readers.holds(current, row(4, company=c)) for c in ("Alpha Audit Co", "Alpha Co", None)]
    assert kept == [False, True, True]
    with pytest.raises(ValidationError, match="end of a text"):
        Directory.model_validate(entry | {"reader": "opendatasoft"})


@pytest.mark.parametrize(
    "changes",
    [
        {"pdf": {"columns": ["number"]}},
        {"pdf": {"cards": [1], "starts_with": "a", "fields": {"company": "a"}}},
        {"pdf": {"cards": [1], "starts_with": "a", "fields": {"company": "(a)"}}},
        {"pdf": {"columns": ["number", "company", "type"]}, "reader": "socrata", "dataset": "a"},
        {"pdf": {"columns": {"number": 1, "company": None}}},
        {"pdf": {"columns": ["number", "number"]}},
        {"pdf": {"columns": ["number", "company", "type"], "titled": False}},
        {"pdf": {"columns": ["number", "company", "type"], "starts": "city"}},
        {"newest_file": {"link": "a.csv", "date": "%Y"}},
        {"newest_file": {"link": "a.csv"}, "more_files": ["https://data.example.com/b.csv"]},
        {"newest_file": {"link": "a.csv"}, "file_request": {"form": {}, "path": "a"}},
        {"reader": "arcgis", "dataset": "0"},
    ],
)
def test_mistakes_in_file_settings_are_refused(changes: dict[str, Any]) -> None:
    entry = table(columns={}, active=[], companies_only=[], always=["name"])
    Directory.model_validate(entry)
    with pytest.raises(ValidationError):
        Directory.model_validate({**entry, "reader": "table_file", "dataset": None, **changes})


# Which lists one call reads


def held_list(name: str, **changes: Any) -> dict[str, Any]:
    return table(id=name, name=f"List {name}") | {"regions": [], "columns": COLUMNS} | changes


COLUMNS = {"address.city": "city", "address.region": "state"}


@pytest.mark.parametrize(
    ("asked", "wanted"),
    [
        ({"place": "Denver, CO"}, ["city", "state-phone", "state", "country-both", "country"]),
        ({"place": "Colorado"}, ["state-phone", "state", "country-both", "country", "city"]),
        ({"place": "US"}, ["country-both", "country", "state-phone", "state", "city"]),
        ({}, ["country-both", "country", "state-phone", "state", "city"]),
        ({"place": "Colorado", "needs": ["phone"]}, ["state-phone", "country-both"]),
    ],
)
async def test_the_closest_and_fullest_lists_come_first(
    settings: Settings, asked: dict[str, Any], wanted: list[str]
) -> None:
    entries = [
        held_list("country", counted=900_000, counted_on="2026-01-01"),
        held_list("country-both", columns=COLUMNS | {"phone": "phone", "website": "site"}),
        held_list("state", regions=["CO"], counted=5_000, counted_on="2026-01-01"),
        held_list("state-phone", regions=["CO"], columns=COLUMNS | {"phone": "phone"}),
        held_list("city", regions=["CO"], cities=["Denver"]),
        # Solar installers in other words, and a list of another state.
        held_list("nearby", industries={"238220": {"words": ["plumbers"]}}),
        held_list("away", regions=["TX"], columns={"address.city": "city"}),
    ]
    held = adapter(settings, socrata([row(1)], []), *entries)
    asked = {"industry": "electricians", **asked}
    result = await call_adapter(held, SEARCH, asked)
    read = [report["id"] for report in result.data["directories"]]
    assert [name for name in read if name != "away"] == wanted
    found = await call_adapter(held, FIND, asked | {"status": "readable"})
    listed = [x["id"] for x in found.data["directories"] if x["id"] != "away"]
    assert listed[: len(wanted)] == wanted


async def test_an_answer_says_what_was_not_read(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listings, "_MOST_DIRECTORIES", 1)
    entries = [
        held_list("near", regions=["CO"]),
        held_list("phones", columns=COLUMNS | {"phone": "phone"}),
        held_list("sites", columns=COLUMNS | {"website": "site"}),
        held_list("nothing"),
    ]
    held = adapter(settings, socrata([row(1), row(2)], []), *entries)
    asked = {"industry": "electricians", "place": "Colorado"}
    result = await call_adapter(held, SEARCH, asked)
    assert result.data["other_directories"] == ["phones", "sites", "nothing"]
    assert result.data["would_add"] == {"phone": ["phones"], "website": ["sites"]}
    notes = " ".join(result.data["notes"])
    assert (
        "2 of 2 rows have no phone. These directories give one and were not read: phones" in notes
    )
    assert "3 more fit and were not read" in notes and result.data["complete"] is False
    # Without another list to name, the answer says that too.
    alone = await call_adapter(held, SEARCH, asked | {"directories": ["near"]})
    notes = " ".join(alone.data["notes"])
    assert "None of the directories that were read gives a website" in notes
    assert "would_add" not in alone.data and "other_sources" not in alone.data


async def test_other_sources_of_the_trade_are_named(settings: Settings) -> None:
    entry = held_list("homes", industries={"623110": {"words": ["nursing homes"]}})
    asked = {"industry": "nursing homes", "place": "Ohio"}
    result = await call_adapter(adapter(settings, socrata([row(1)], []), entry), SEARCH, asked)
    [source] = [x for x in result.data["other_sources"] if x["id"] == "cms-nursing-homes"]
    assert source["next"]["provider"] == "cms-provider-metrics" and "phone" in source["has"]
    empty = adapter(settings, socrata([], []), table())
    with pytest.raises(InvalidOptions, match="Other Pergamon sources do: cms-nursing-homes"):
        await call_adapter(empty, SEARCH, asked)


async def test_a_large_file_does_not_hold_the_others(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = socrata([row(1), row(2)], [])
    running, most = 0, 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.8 if request.url.path == "/big.csv" else 0.05)
        running -= 1
        if request.url.path == "/big.csv":
            return httpx.Response(200, text=lines(HEADER, ("7", "Big File", "Denver", "EC")))
        return good(request)

    big = held_list(
        "big",
        reader="table_file",
        dataset=None,
        base="https://files.example.com/big.csv",
        columns={"address.city": "city"},
        active=[],
    )
    monkeypatch.setattr(listings, "_CALL_SECONDS", 0.4)
    held = adapter(settings, handler, big, held_list("fast"), held_list("other"))  # type: ignore[arg-type]
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    status = {x["id"]: x for x in result.data["directories"]}
    assert most == 3 and status["fast"]["status"] == status["other"]["status"] == "read"
    assert "Name big alone in directories" in status["big"]["error"] and result.page.next_cursor
    alone = {"industry": "electricians", "directories": ["big"]}
    assert names(await call_adapter(held, SEARCH, alone)) == ["Big File"]
    # The file is kept, so the full question reads it now.
    again = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert "Big File" in names(again)


def slow_table(seconds: float, slow: str = "slow.example.com") -> Any:
    good = socrata([row(n) for n in range(1, 60)], [])

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == slow:
            await asyncio.sleep(seconds)
        return good(request)

    return handler


async def test_rows_of_the_quick_list_come_before_the_slow_one_is_done(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listings, "_SOON_SECONDS", 0.3)
    slow = held_list("slow", base="https://slow.example.com")
    held = adapter(settings, slow_table(20), held_list("quick"), slow)
    began = time.monotonic()
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "limit": 10})
    assert time.monotonic() - began < 5
    # The quick list fills up the share of the slow one.
    assert {x["directory"] for x in result.data["listings"]} == {"quick"}
    assert result.data["count"] == 10 and result.data["complete"] is False
    status = {x["id"]: x for x in result.data["directories"]}
    assert status["slow"]["status"] == "failed"
    assert "Name slow alone in directories" in status["slow"]["error"]
    assert any("Could not read slow." in note for note in result.data["notes"])


async def test_a_slow_list_gets_time_when_no_other_list_has_rows(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listings, "_SOON_SECONDS", 0.1)
    slow = held_list("slow", base="https://slow.example.com")

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host != "slow.example.com":
            return socrata([], [])(request)
        reply: httpx.Response = await slow_table(0.4)(request)
        return reply

    held = adapter(settings, handler, held_list("empty"), slow)  # type: ignore[arg-type]
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "limit": 5})
    assert {x["directory"] for x in result.data["listings"]} == {"slow"}


async def test_all_rows_on_one_page_need_no_count(settings: Settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["$select"])
        return httpx.Response(200, json=[row(1), row(2)])

    held = adapter(settings, handler, table(companies_only=[]))
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert len(asked) == 1 and "count" not in asked[0]
    assert result.data["directories"][0]["publisher_total"] == 2


# The state of a row without a column for it


async def test_a_list_of_one_state_shows_the_state_on_every_row(settings: Settings) -> None:
    columns = {"address.city": "city", "address.postal_code": "zip", "county": "county"}
    rows = [
        row(1, state=None, zip=None, county="Kent"),
        row(2, state=None, zip="82001-1234"),
        row(3, state=None, zip=None),
    ]

    async def shown(**changes: Any) -> list[tuple[Any, ...]]:
        entry = table(columns=columns, always=["name"], **changes)
        held = adapter(settings, socrata(rows, []), entry)
        result = await call_adapter(held, SEARCH, {"industry": "238210", "place": "Colorado"})
        parts = ("city", "region", "country")
        return [tuple(x["address"].get(p) for p in parts) for x in result.data["listings"]]

    # Without all_in only a postal code tells the state.
    nothing = ("DENVER", None, None)
    assert await shown() == [nothing, ("DENVER", "WY", "US"), nothing]
    here = ("DENVER", "CO", "US")
    assert await shown(all_in="region") == [here] * 3
    assert await shown(all_in="county") == [here, ("DENVER", "WY", "US"), nothing]
    only_country = ("DENVER", None, "US")
    assert (await shown(all_in="country"))[0] == only_country
    needed = Directory.model_validate(table(columns=columns, always=["name"], all_in="region"))
    assert needed.holds("region") and needed.holds("country")


@pytest.mark.parametrize(
    ("text", "countries", "found"),
    [
        ("80202", ("US",), ("US", "CO")),
        ("80202-1234", ("US", "CA"), ("US", "CO")),
        ("K1A 0B1", ("CA",), ("CA", "ON")),
        ("K1A0B1", ("US",), None),
        ("80202", ("FR",), None),
        ("80202", ("US", "WORLD"), None),
        ("4000", ("AU",), ("AU", "QLD")),
        ("2600", ("AU",), ("AU", "ACT")),
        ("nothing", ("US",), None),
    ],
)
def test_a_postal_code_names_the_state_of_a_row(
    text: str, countries: tuple[str, ...], found: tuple[str, str] | None
) -> None:
    assert entries.region_of_postal(text, countries) == found


@pytest.mark.parametrize(
    "changes",
    [
        {"all_in": "city"},
        {"all_in": "county"},
        {"all_in": "region", "regions": ["CO", "WY"]},
        {"all_in": "country", "country": "WORLD", "regions": []},
    ],
)
def test_all_in_needs_one_place(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="all_in"):
        Directory.model_validate(table(**changes))


# Files and lists that a site gives on request


async def test_a_file_that_the_site_makes_on_request(settings: Settings) -> None:
    asked: list[tuple[str, str, str]] = []
    reply: Any = {"File": {"Uri": "\\Storage\\Roster_7.csv"}}

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append((request.method, request.url.path, request.content.decode()))
        if request.method == "POST":
            return httpx.Response(200, json=reply)
        return httpx.Response(200, text=lines(HEADER, ("1", "Alpha Electric", "Denver", "EC")))

    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/make/",
        file_request={"form": {"kind": "45", "name": ""}, "path": "File.Uri"},
        columns={"address.city": "city"},
        active=[],
    )
    result = await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})
    assert names(result) == ["Alpha Electric"]
    assert asked == [("POST", "/make/", "kind=45&name="), ("GET", "/Storage/Roster_7.csv", "")]
    away = {"File": {"Uri": "https://a.example.org/b"}}
    for reply in ({}, [], {"File": {"Uri": None}}, away):  # noqa: B007
        with pytest.raises(UpstreamError, match=r"made no file|a\.example\.org"):
            await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})

    def blocked(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<h1>Just a moment</h1>")

    with pytest.raises(UpstreamError, match="made no file"):
        await call_adapter(adapter(settings, blocked, entry), SEARCH, {"industry": "238210"})


async def test_owners_with_a_row_each_are_one_company_on_a_map_layer(settings: Settings) -> None:
    rows = [row(1) | {"number": n} for n in (1, 1, 2)]
    counted: list[dict[str, str]] = []
    plain = arcgis(rows, [])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("returnCountOnly"):
            counted.append(dict(request.url.params))
            return httpx.Response(200, json={"count": 2})
        return plain(request)

    entry = arcgis_entry(repeats=True, companies_only=[])
    result = await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})
    assert [x["id"] for x in result.data["listings"]] == ["ex-electricians:1", "ex-electricians:2"]
    assert result.data["directories"][0]["publisher_total"] == 2 and result.data["complete"]
    assert counted[0]["returnDistinctValues"] == "true" and counted[0]["outFields"] == "number"
    with pytest.raises(ValidationError, match="one key column"):
        Directory.model_validate(arcgis_entry(repeats=True, key_column=["number", "city"]))


async def test_the_lines_of_a_text_in_json_can_stay_apart(settings: Settings) -> None:
    def part(expression: str) -> dict[str, Any]:
        return {"source": ["place@lines"], "pattern": expression}

    entry = cards(
        reader="json_list",
        key_column="id",
        name_column="name",
        columns={
            "address.street": part(r"^(.+) \| [^|]+$"),
            "address.city": part(r"\| ([^|,]+), [A-Z]{2}"),
        },
        pages={"rows": "found"},
    )
    held = {
        "id": 7,
        "name": "Alpha Moving",
        "place": "1 Main St\r\nSuite 5<br />Denver, CO 80202\n",
    }
    reply = {"found": [held, {"id": 8, "name": "Bravo", "place": None}]}
    given = adapter(settings, lambda _: httpx.Response(200, json=reply), entry)
    result = await call_adapter(given, SEARCH, {"industry": "movers"})
    first, second = result.data["listings"]
    assert first["address"] == {"street": "1 Main St Suite 5", "city": "Denver"}
    assert "address" not in second


async def test_the_value_of_a_part_goes_into_a_parameter(settings: Settings) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        return page(*MEMBERS[:1])

    pages = {
        "rows": "div.card",
        "frame": "div.list",
        "send": "form",
        "params": {"action": "find", "zip": "{region}"},
        "each": {"region": {"CO": "80202", "TX": "78701"}},
    }
    held = adapter(settings, handler, cards(pages=pages, columns={}))
    await call_adapter(held, SEARCH, {"industry": "movers", "place": "Texas"})
    assert sent == ["action=find&zip=78701"]


# What comes closest when no list answers


async def test_no_list_in_the_place_names_what_comes_closest(settings: Settings) -> None:
    trade = {"industries": {"441222": {"words": ["boat dealers"]}}}
    held = adapter(
        settings,
        socrata([row(1)], []),
        table(id="ex-ohio", **trade) | {"regions": ["OH"]},
        table(id="ex-texas", **trade) | {"regions": ["TX"]},
    )
    asked = {"industry": "boat dealers", "place": "Omaha, NE"}
    with pytest.raises(InvalidOptions, match="Lists of this trade in other places: ") as caught:
        await call_adapter(held, SEARCH, asked)
    closest = caught.value.details
    assert {entry["id"] for entry in closest["same_trade_elsewhere"]} == {"ex-ohio", "ex-texas"}
    assert "ex-ohio (OH)" in caught.value.message and "Omaha, NE" in caught.value.message
    first = closest["any_trade"][0]["next"]
    assert first["options"] == {"query": "boat dealers", "location": "Omaha, NE"}
    # Lists of another country are no help for this one, so only the countries are named.
    abroad = {"industry": "boat dealers", "place": "Wales"}
    with pytest.raises(InvalidOptions, match="Lists of this trade cover US so far") as caught:
        await call_adapter(held, SEARCH, abroad)
    assert "any_trade" not in caught.value.details


async def test_lists_without_a_row_name_what_comes_closest(settings: Settings) -> None:
    held = adapter(settings, socrata([], []), table())
    asked = {"industry": "electricians", "place": "Denver, CO"}
    result = await call_adapter(held, SEARCH, asked)
    assert result.data["listings"] == [] and result.data["closest"]["any_trade"]
    assert any("take any trade" in note for note in result.data["notes"])
    filled = adapter(settings, socrata([row(1)], []), table())
    result = await call_adapter(filled, SEARCH, asked)
    assert "closest" not in result.data


async def test_an_unknown_trade_and_no_place_says_so(settings: Settings) -> None:
    held = adapter(settings, socrata([row(1)], []), table())
    with pytest.raises(InvalidOptions, match="Pergamon knows no list of this trade"):
        await call_adapter(held, SEARCH, {"industry": "widget polishers"})


async def test_directories_find_names_what_comes_closest(settings: Settings) -> None:
    held = adapter(settings, socrata([row(1)], []), table())
    options = {"industry": "electricians", "place": "Omaha, NE"}
    result = await call_adapter(held, "directories.find", options)
    assert not any(entry["status"] == "readable" for entry in result.data["directories"])
    assert result.data["closest"]["same_trade_elsewhere"][0]["id"] == "ex-electricians"


def test_general_sources_take_the_options_they_are_given(settings: Settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    models = {
        (held.provider_id, capability.id): capability.input_model
        for held in build_adapters(settings, http)
        for capability in held.descriptor.capabilities
    }
    asked = entries.asked_industry("dog groomers")
    assert len(listings.any_trade_sources(asked, parse_place("Tulsa, OK"))) == 3
    assert len(listings.any_trade_sources(asked, parse_place("Oklahoma"))) == 1
    assert not listings.any_trade_sources(asked, parse_place("Lyon, France"))
    for place in ("Tulsa, OK", "Oklahoma"):
        for source in listings.any_trade_sources(asked, parse_place(place)):
            call: Any = source
            key = (call["next"]["provider"], call["next"]["capability"])
            models[key].model_validate(call["next"]["options"])


def test_the_code_for_all_other_services_ties_no_trades() -> None:
    asked = entries.asked_industry("wedding planners")
    assert entries.closeness(asked, ["812990"], ["move management companies"]) == 0
    assert entries.closeness(entries.asked_industry("tennis clubs"), ["713940"], ["gyms"]) == 1


def test_trades_of_the_truck_register() -> None:
    entry = entries.directories()["us-dot-home-and-vehicle-services"]
    for trade in ("home builders", "remodelers", "home inspectors", "pool service companies"):
        score, _ = entries.matched_industries(entry, entries.asked_industry(trade))
        assert score == 5, trade
    question = readers.Question(industries=(entry.industries["236115"],))
    parts = readers.table_parts(entry, question)
    kept = [
        name
        for name in ("EXAMPLE HOME BUILDERS LLC", "EXAMPLE HOME BUILDERS ASSOCIATION", "EXAMPLE CO")
        if all(
            readers.holds(part, {"legal_name": name, "mcs150_date": "01-JAN-26"})
            for part in parts.values()
        )
    ]
    assert kept == ["EXAMPLE HOME BUILDERS LLC"]


# Long questions and short replies


async def test_a_long_arcgis_question_is_posted(settings: Settings) -> None:
    sent: list[tuple[str, int]] = []
    plain = arcgis([row(1) | {"number": 1}], [])

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, len(str(request.url))))
        if request.method == "POST":
            form = {name: value[0] for name, value in parse_qs(request.content.decode()).items()}
            request = httpx.Request("GET", str(request.url), params=form)
        return plain(request)

    # 1,100 letters in all, and more than twice that with percent signs.
    words = [f"*{'é' * 10}{n}" for n in range(30)]
    industries = {"238210": {"words": ["electricians"], "where": {"type": words}}}
    entry = arcgis_entry(industries=industries)
    await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "electricians"})
    assert [method for method, _ in sent] == ["GET", "POST", "POST", "POST"]
    assert all(size < 2000 for _, size in sent)


async def test_an_arcgis_service_says_why_it_refuses(settings: Settings) -> None:
    def refusing(*details: str) -> Handler:
        plain = arcgis([row(1)], [])
        error = {"error": {"code": 400, "message": "", "details": list(details)}}

        def handler(request: httpx.Request) -> httpx.Response:
            asked = request.url.path.endswith("/query")
            return httpx.Response(200, json=error) if asked else plain(request)

        return handler

    asked = {"industry": "electricians"}
    held = adapter(settings, refusing("'where' parameter is invalid"), arcgis_entry())
    with pytest.raises(UpstreamError, match="'where' parameter is invalid"):
        await call_adapter(held, SEARCH, asked)
    held = adapter(settings, refusing("SQL query is nested too deeply."), arcgis_entry())
    with pytest.raises(InvalidOptions, match="Name one trade"):
        await call_adapter(held, SEARCH, asked)


async def test_an_arcgis_page_that_ends_early_is_read_on(settings: Settings) -> None:
    rows = [row(n) | {"number": n} for n in range(1, 6)]
    plain, asked = arcgis(rows, [], maxRecordCount=100), []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "resultOffset" not in params:
            return plain(request)
        start = int(params["resultOffset"])
        asked.append((start, int(params["resultRecordCount"])))
        found = [{"attributes": held} for held in rows[start : start + 2]]
        more = {"exceededTransferLimit": True} if start + 2 < len(rows) else {}
        return httpx.Response(200, json={"features": found} | more)

    # Companies are counted here, so the count does not say how many rows there are.
    entry = arcgis_entry(repeats=True, companies_only=[])
    result = await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})
    assert result.data["count"] == 5 and result.data["complete"]
    assert [start for start, _ in asked] == [0, 2, 4]


async def test_a_question_too_long_for_an_address_says_what_to_do(settings: Settings) -> None:
    held = adapter(settings, lambda _: httpx.Response(414), table())
    with pytest.raises(InvalidOptions, match="Name one trade"):
        await call_adapter(held, SEARCH, {"directories": ["ex-electricians"]})


async def test_the_name_of_a_column_over_two_lines(settings: Settings) -> None:
    book = Workbook()
    book.active.append(["LICENSE\nTYPE", "number", "company"])
    book.active.append(["EC", "1", "Alpha Electric"])
    book.active.append(["GONE", "2", "Bravo Electric"])
    excel = io.BytesIO()
    book.save(excel)
    for written in ("LICENSE TYPE", "LICENSE\nTYPE"):
        entry = table(
            reader="table_file",
            dataset=None,
            base="https://data.example.com/list",
            columns={"license.type": written},
            industries={"238210": {"words": ["electricians"]}},
            active=[{"column": "LICENSE TYPE", "op": "eq", "value": "EC"}][: " " in written],
            companies_only=[],
            always=["name"],
        )
        held = adapter(settings, lambda _: httpx.Response(200, content=excel.getvalue()), entry)
        result = await call_adapter(held, SEARCH, {"industry": "electricians"})
        assert names(result)[0] == "Alpha Electric"
        assert result.data["count"] == (1 if " " in written else 2)
        assert result.data["listings"][0]["license"] == {"type": "EC"}


async def test_the_one_city_of_a_list_is_not_shown_for_a_firm_from_elsewhere(
    settings: Settings,
) -> None:
    columns = {"address.region": "state"}
    entry = table(columns=columns, cities=["Denver"], all_in="city", always=["name"])
    rows = [row(1, state=None), row(2, state="CO"), row(3, state="TX")]
    held = adapter(settings, socrata(rows, []), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    shown = [listing["address"] for listing in result.data["listings"]]
    here = {"city": "Denver", "region": "CO", "country": "US"}
    assert shown == [here, here, {"region": "TX", "country": "US"}]


async def test_words_of_a_question_do_not_fill_places_of_the_entry(settings: Settings) -> None:
    sent: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(dict(request.url.params))
        return page(*MEMBERS[:1])

    pages = {
        "rows": "div.card",
        "frame": "div.list",
        "each": {"region": {"CO": "80202", "TX": "78701"}},
        "filters": {"query": "q"},
    }
    held = adapter(settings, handler, cards(pages=pages, columns={}))
    asked = {"industry": "movers", "place": "Texas", "query": "a{region}b"}
    await call_adapter(held, SEARCH, asked)
    assert sent[0]["region"] == "78701" and "78701" not in sent[0]["q"]


def test_a_database_reads_equal_loosely_and_a_file_does_not() -> None:
    active = readers.matching("Status", "ACTIVE")
    assert not readers.holds(active, {"Status": "Active   "})
    assert readers.holds(active, {"Status": "Active   "}, loose=True)
    assert not readers.holds(active, {"Status": "Inactive"}, loose=True)
    no_end = Filter(column="Ended", op="eq", value="")
    assert readers.holds(no_end, {"Ended": None}, loose=True)
    assert not readers.holds(no_end, {"Ended": "2024"}, loose=True)
    other = Filter(column="Status", op="ne", value="CLOSED")
    assert not readers.holds(other, {"Status": "Closed "}, loose=True)


def test_a_group_of_several_trades_is_not_called_by_the_first_one() -> None:
    trades = {
        "81": {"words": ["salons", "banks"], "where": {"kind": "S"}, "mixed": True},
        "722": {"words": ["restaurants"], "where": {"kind": "F"}},
    }
    entry = Directory.model_validate(table(industries=trades))
    score, found = matched_industries(entry, asked_industry("salons"))
    assert (score, [trade.label for trade in found.values()]) == (2, ["salons or banks"])
    with pytest.raises(ValidationError):
        entries.Industry(words=("salons",), mixed=True)


def test_a_question_for_a_whole_branch_gets_every_kind_of_it() -> None:
    entry = directories()["la-commercial-contractors"]
    score, found = matched_industries(entry, asked_industry("contractors"))
    assert score == 3 and len(found) > 20
    assert asked_industry("electrical contractors").branch == ()


@pytest.mark.parametrize(
    "text", ["2027-06-30T00:00:00.000", "2027-06-30 00:00:00", "2027-06-30 16:00:26.99+00"]
)
def test_a_day_with_a_time_is_shown_as_a_day(text: str) -> None:
    assert (found := listings._ISO_TIME.fullmatch(text)) and found[1] == "2027-06-30"


def test_a_list_kept_for_the_trade_comes_before_a_list_of_every_business() -> None:
    kentucky = parse_place("Kentucky")
    ranked = _ranked(directories().values(), asked_industry("nursing homes"), kentucky, ())
    names = [entry.id for _, entry in ranked]
    assert names.index("ky-nursing-homes") < names.index("ky-louisville-businesses")


# Bought data, one company in several lists, and more shapes of files and pages


async def test_bought_data_comes_last_and_says_so(settings: Settings) -> None:
    guess = held_list("a-guess", bought=True, industries={"238210": {"words": ["electricians"]}})
    words = {"238210": {"words": ["electrical contractors"]}}
    held = adapter(
        settings, socrata([row(1)], []), guess, held_list("z-register", industries=words)
    )
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "limit": 10})
    register, bought = result.data["directories"]
    # The register uses other words for the trade, and still it comes first.
    assert (register["id"], bought["id"]) == ("z-register", "a-guess")
    assert "guess" in bought["bought_data"] and "bought_data" not in register
    marked = {x["directory"]: x.get("bought_data") for x in result.data["listings"]}
    assert marked == {"z-register": None, "a-guess": True}
    assert any("1 of 2 rows are from bought data" in note for note in result.data["notes"])
    found = await call_adapter(held, FIND, {"industry": "electricians", "status": "readable"})
    assert [bool(x.get("bought_data")) for x in found.data["directories"]] == [False, True]


async def test_rows_of_one_company_stand_together_with_the_fullest_first(
    settings: Settings,
) -> None:
    rows = [
        row(1, company="Blue Spark Electric LLC"),
        row(2, company="Red Wire"),
        row(3, company="Blue Spark Electric", street="1 Main St Ste 200", staff="7"),
        row(4, company="Blue Spark Electric Inc", street="1 Main Street", phone="303-555-0101"),
        # A chain: the same name in the same city, and two shops.
        row(5, company="Volt Shop", street="2 Oak Ave", phone="303-555-0105"),
        row(6, company="Volt Shop", street="9 Elm Rd", phone="303-555-0106"),
        row(7, company="Blue Spark Electric", city="BOULDER"),
    ]
    held = adapter(settings, socrata(rows, []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    order = [listing["id"].split(":")[1] for listing in result.data["listings"]]
    assert order == ["4", "3", "1", "2", "5", "6", "7"]
    matched = {x["id"].split(":")[1] for x in result.data["listings"] if "possible_matches" in x}
    assert matched == {"1", "3", "4"}


async def test_enough_rows_do_not_wait_for_a_slow_list(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(listings, "_ENOUGH_SECONDS", 0.2)
    monkeypatch.setattr(listings, "_AGAIN_SECONDS", 0.05)
    slow = held_list("slow", base="https://slow.example.com")
    held = adapter(settings, slow_table(20), held_list("quick"), slow)
    for most in (3.0, 0.2):
        began = time.monotonic()
        result = await call_adapter(held, SEARCH, {"industry": "electricians", "limit": 10})
        # The second time the slow publisher is known, so it holds nobody.
        assert time.monotonic() - began < most
        assert result.data["count"] == 10
        assert {x["id"]: x["status"] for x in result.data["directories"]}["slow"] == "failed"


FLAT = """<div class="list"><p>All members</p><h2>Colorado</h2>
<h3>Example Foods</h3><p>1 Main St<br>Denver</p><p>303-555-0101</p>
<h3>Next Foods</h3><p>2 Main St<br>Boulder</p>
<h2>Utah</h2><h3>Last Foods</h3><p>3 Main St<br>Provo</p><p>801-555-0103</p></div>"""


async def test_companies_without_a_box_and_with_a_heading_above(settings: Settings) -> None:
    entry = cards(
        key_column="h3",
        columns={
            "address.region": "@above:h2",
            "address.city": {"source": ["p@lines"], "pattern": r"\| (.*)$"},
            "phone": {"source": ["@lines"], "pattern": r"(\d{3}-\d{3}-\d{4})"},
        },
        pages={"rows": "h3", "frame": "div.list", "flat": True},
    )
    held = adapter(settings, lambda _: httpx.Response(200, html=FLAT), entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    shown = [
        (x["name"], x["address"]["region"], x["address"]["city"], x.get("phone"))
        for x in result.data["listings"]
    ]
    assert shown == [
        ("Example Foods", "CO", "Denver", "+13035550101"),
        ("Next Foods", "CO", "Boulder", None),
        ("Last Foods", "UT", "Provo", "+18015550103"),
    ]
    with pytest.raises(ValidationError, match="html_cards"):
        Directory.model_validate(table(columns={"county": "@above:h2"}, always=["name"]))


async def test_people_of_one_company_become_one_row(settings: Settings) -> None:
    text = """<div class="list"><li><b>Example Co</b><i>Toledo</i></li>
    <li><b>Other Co</b></li><li><b>EXAMPLE CO</b><i>Akron</i><u>330-555-0101</u></li></div>"""
    entry = cards(
        repeats=True,
        key_column="b",
        name_column="b",
        columns={"address.city": "i", "phone": "u"},
        pages={"rows": "li", "frame": "div.list"},
    )
    held = adapter(settings, lambda _: httpx.Response(200, html=text), entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    first, second = result.data["listings"]
    assert (first["name"], first["address"]["city"], first["phone"]) == (
        *("Example Co", "Toledo"),
        "+13305550101",
    )
    assert second["name"] == "Other Co"
    assert result.data["directories"][0]["publisher_total"] == 2
    one = await call_adapter(held, GET, {"id": first["id"]})
    assert one.data["listing"]["phone"] == "+13305550101"
    with pytest.raises(ValidationError, match="repeats"):
        Directory.model_validate(cards(repeats=True))


FOLDER = (
    '<script>Box.config = {}; Box.postStreamData = {"/app": {"items": [%s], "pageCount": 1}, '
    '"other": 1};</script>'
)


def box_entry() -> dict[str, Any]:
    return table(
        reader="table_file",
        dataset=None,
        base="https://state.app.box.com/s/abc123/folder/9",
        box_files=r"_Data\d+\.xls$",
        delimiter="\t",
        quotes=False,
        columns={"address.city": "city"},
        active=[],
    )


async def test_files_of_a_public_box_folder(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(readers, "_LARGE_FILE", 10)
    names_of = ["Board_Data01.xls", "Board_Data00.xls", "Board_Counts.csv"]
    items = ",".join(
        json.dumps({"typedID": f"f_{n}", "name": name}) for n, name in enumerate(names_of)
    )
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path == "/s/abc123/folder/9":
            return httpx.Response(200, html=FOLDER % items)
        number = request.url.params.get("file_id")
        if number:
            assert request.url.params["shared_name"] == "abc123"
            return httpx.Response(
                302, headers={"location": f"https://public.boxcloud.com/{number}"}
            )
        n = request.url.path.removeprefix("/f_")
        firm = f'Firm{n} "Best Electric'
        return httpx.Response(200, text=f"number\tcompany\tcity\ttype\n{n}\t{firm}\tDenver\tEC\n")

    held = adapter(settings, handler, box_entry())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    # A quote sign in a name is a letter here, so it does not swallow the next line.
    assert names(result) == ['Firm1 "Best Electric', 'Firm0 "Best Electric']
    assert len(asked) == 5
    again = await call_adapter(held, SEARCH, {"industry": "electricians", "query": "firm0"})
    assert names(again) == ['Firm0 "Best Electric'] and len(asked) == 5
    odd_count = (FOLDER % "").replace('"pageCount": 1', '"pageCount": "many"')
    for page_text, told in (
        (FOLDER % "", "no file like"),
        (odd_count, "no file like"),
        ("<h1>Wait</h1>", "not the Box folder"),
    ):

        def changed(request: httpx.Request, page_text: str = page_text) -> httpx.Response:
            return httpx.Response(200, html=page_text)

        with pytest.raises(UpstreamError, match=told):
            await call_adapter(
                adapter(settings, changed, box_entry()), SEARCH, {"industry": "electricians"}
            )


async def test_a_roster_made_through_the_form_of_a_page(settings: Settings) -> None:
    form = """<form id="f"><input type="hidden" name="__STATE" value="x1"><input name="city">
    <input type="checkbox" name="all" value="on"><input type="submit" name="go" value="Go">
    <select name="state"><option value="">Any</option><option value="OH">Ohio</option></select>
    </form>"""
    sent: list[str] = []
    ready = "<a onclick='OpenFile(77, 1)'>Your file</a>"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            sent.append(request.content.decode())
            return httpx.Response(302, headers={"location": "/ready"})
        if request.url.path == "/ready":
            return httpx.Response(200, html=ready)
        if request.url.path == "/file":
            assert request.url.params["n"] == "77"
            return httpx.Response(200, text=lines(HEADER, ("1", "Alpha Electric", "Denver", "EC")))
        return httpx.Response(200, html=form)

    asked = {
        "form": {"kind": ["63", "64"], "go": "Go"},
        "page_form": "form#f",
        "find": r"OpenFile\((\d+)",
        "then": "https://data.example.com/file?n={}",
    }
    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/make",
        file_request=asked,
        columns={"address.city": "city"},
        active=[],
    )
    result = await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})
    assert names(result) == ["Alpha Electric"]
    assert sent == ["__STATE=x1&city=&state=&kind=63&kind=64&go=Go"]
    ready = "<p>No roster</p>"
    with pytest.raises(UpstreamError, match="made no file"):
        await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})
    for wrong in ({"path": "a"}, {"find": None}, {"find": "none"}):
        with pytest.raises(ValidationError):
            Directory.model_validate(entry | {"file_request": asked | wrong})


async def test_cards_of_one_section_under_the_heading_of_a_county(settings: Settings) -> None:
    plan = {
        "cards": [40, 300],
        "starts_with": "^[^(]",
        "fields": {"name": r"^([^|]*)", "phone": r"\| (\(\d{3}\) \d{3}-\d{4})"},
        "on_pages": "^SEPTIC",
        "gap": 4,
        "headings": {"county": {"lefts": [30, 290], "fits": "[A-Z][a-z]+"}},
    }
    entry = pdf_entry() | {
        "pdf": plan,
        "key_column": "name",
        "name_column": "name",
        "columns": {"county": "county", "phone": "phone"},
        "always": ["name"],
    }
    other = [(40.0, 760.0, "PLUMBERS"), (40.0, 700.0, "Wrong Section Co")]
    one = [(200.0, 780.0, "SEPTIC PUMPERS"), (30.0, 700.0, "Adams"), (290.0, 700.0, "Boulder")]
    one += [(40.0, 690.0, "Alpha Septic"), (44.0, 660.0, "\\(303\\) 555-0101")]
    one += [(300.0, 690.0, "Beta Septic"), (304.0, 680.0, "\\(303\\) 555-0102")]
    two = [(200.0, 780.0, "SEPTIC PUMPERS"), (40.0, 690.0, "Gamma Septic")]
    file = pdf_file(other, one, two)
    result = await read_pdf(settings, file, entry | {"pdf": plan | {"starts_with": "^[A-Z][a-z]"}})
    shown = [(x["name"], x["county"], x.get("phone")) for x in result.data["listings"]]
    assert shown == [
        ("Alpha Septic", "Adams", "+13035550101"),
        ("Beta Septic", "Boulder", "+13035550102"),
        # The heading of the page before still counts.
        ("Gamma Septic", "Boulder", None),
    ]
    with pytest.raises(UpstreamError, match="no page belongs"):
        await read_pdf(settings, file, entry | {"pdf": plan | {"on_pages": "^HOTELS"}})


def test_shipped_lists_of_bought_data_are_marked() -> None:
    unmarked = [
        entry.id
        for entry in directories().values()
        if re.search(r"(?i)\bbought\b", entry.limits) and not entry.bought
    ]
    assert not unmarked


@pytest.mark.parametrize(
    ("name", "person"),
    [
        ("EXAMPLE, JANE", True),
        ("Example, Jane A DDS", True),
        ("Example Jr., Jane, MD", True),
        ("DE LA EXAMPLE, JANE", True),
        ("CIGAR BOX, THE", False),
        ("BRICK, THE", False),
        ("Plumbing, Heating", False),
        ("Example, Attorneys", False),
        ("Example, Inc.", False),
        ("Example, Other & Third", False),
        ("Example, Other and Third LLP", False),
        ("Example Dental", False),
    ],
)
def test_a_name_in_the_order_of_a_phone_book_is_a_person(name: str, person: bool) -> None:
    assert listings.is_person_name(name) is person


async def test_people_that_no_column_marks_are_left_out(settings: Settings) -> None:
    rows = [row(1), row(2, company="EXAMPLE, JANE A")]
    held = adapter(settings, socrata(rows, []), table())
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert names(result) == ["Firm1 Electric LLC"]
    assert result.data["directories"][0]["people_left_out"] == 1


def test_lists_with_a_phone_get_more_of_the_answer() -> None:
    plain = held_list("plain", columns={"address.city": "city"})
    phone = held_list("phone", columns={"address.city": "city", "phone": "phone"})
    bought = held_list("bought", columns={"address.city": "city", "phone": "phone"}, bought=True)
    given = [Directory.model_validate(x) for x in (phone, plain, bought)]
    assert listings._shares(given, 25) == [13, 6, 6]
    assert sum(listings._shares(given, 2)) == 2 and listings._shares(given, 3) == [1, 1, 1]


async def test_free_room_goes_to_a_list_with_a_phone(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        held = [] if request.url.host == "empty.example.com" else [row(n) for n in range(20)]
        return socrata(held, [])(request)

    def one(name: str, *without: str) -> dict[str, Any]:
        base = f"https://{name}.example.com"
        held = table(id=f"ex-{name}", base=base)
        held["columns"] = {k: v for k, v in held["columns"].items() if k not in without}
        return held

    held = adapter(settings, handler, one("plain", "phone", "website"), one("phone"), one("empty"))
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "limit": 8})
    shown = {read["id"]: read["returned"] for read in result.data["directories"]}
    assert shown == {"ex-plain": 1, "ex-phone": 7, "ex-empty": 0}


async def test_cards_inside_a_json_reply(settings: Settings) -> None:
    card = """<div class="member"><strong class="name">Firm %d Trailers</strong>
    <span class="address">%d Main St<br/>Anytown, IA 50112<br/>USA</span>
    <span class="phone">515.555.0100</span><div class="on-hover">
    <a class="btn" href="/dealers/firm-%d">Profile</a><div class="social-icons">
    <a class="icon" href="http://www.firm%d.example.com"><i class="novicon-networking"></i></a>
    </div></div></div>"""
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        page = int(parse_qs(sent[-1]).get("pageNumber", ["1"])[0])
        numbers = range((page - 1) * 12 + 1, min(page * 12, 14) + 1)
        text = "".join(card % (n, n, n, n) for n in numbers)
        return httpx.Response(200, json={"Status": "OK", "TotalCount": 14, "Html": text})

    entry = {name: value for name, value in cards().items() if name in Directory.model_fields}
    for name in ("reader", "key_column", "name_column", "columns", "pages"):
        del entry[name]
    entry |= {
        "preset": "novi_ams",
        "country": "US",
        "base": "https://movers.example.com/members/directory-customer-list",
        "pages": {"params": {"directoryID": "629"}},
    }
    held = adapter(settings, handler, entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers", "limit": 20})
    assert len(names(result)) == 14 and result.data["complete"]
    assert result.data["directories"][0]["publisher_total"] == 14
    first = result.data["listings"][0]
    assert first["id"] == "ex-movers:firm-1" and first["domain"] == "firm1.example.com"
    assert first["address"] == {
        **{"street": "1 Main St", "city": "Anytown", "region": "IA"},
        **{"postal_code": "50112", "country": "US"},
    }
    assert sent == ["directoryID=629", "directoryID=629&pageNumber=2"]

    def changed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"Status": "Error"})

    with pytest.raises(UpstreamError):
        await call_adapter(adapter(settings, changed, entry), SEARCH, {"industry": "movers"})


async def test_json_after_a_name_in_a_script(settings: Settings) -> None:
    text = """<script>var OTHER = [1]; var MARKERS = [{"id": "7", "title": "Firm7 [East]; Co"}];
    var MORE = {a: 'b'};</script>"""
    entry = cards(
        reader="json_list",
        key_column="id",
        name_column="title",
        columns={},
        pages={"script_after": r"MARKERS\s*=\s*"},
    )
    held = adapter(settings, lambda _: httpx.Response(200, html=text), entry)
    assert names(await call_adapter(held, SEARCH, {"industry": "movers"})) == ["Firm7 [East]; Co"]
    gone = adapter(settings, lambda _: httpx.Response(200, html="<h1>Wait</h1>"), entry)
    with pytest.raises(UpstreamError):
        await call_adapter(gone, SEARCH, {"industry": "movers"})


@pytest.mark.parametrize("large", [10, 10**6])
async def test_the_lines_of_a_cell_in_a_file_can_stay_apart(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, large: int
) -> None:
    monkeypatch.setattr(readers, "_LARGE_FILE", large)
    file = 'number,company,place,type\n7,Example Meats,"1 Main Ave \r\nElroy WI 53929-8832",EC\n'
    entry = table(
        reader="table_file",
        dataset=None,
        base="https://data.example.com/meat.csv",
        columns={
            "address.street": {"source": ["place@lines"], "pattern": r"^([^|]*) \|"},
            "address.city": {"source": ["place@lines"], "pattern": r"\| (.*) [A-Z]{2} \d{5}"},
        },
        active=[],
    )
    held = adapter(settings, lambda _: httpx.Response(200, text=file), entry)
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    address = result.data["listings"][0]["address"]
    assert (address["street"], address["city"]) == ("1 Main Ave", "Elroy")


async def test_a_line_that_stands_a_little_off_goes_to_the_nearest_row(settings: Settings) -> None:
    cells: list[tuple[Any, ...]] = []
    for number, y in enumerate((650, 600, 550), 1):
        cells += [cell for cell in pdf_row(y, number, "") if cell[2]]
        cells += [(90, y + 6, f"Center {number} for"), (90, y - 8, "Children")]
    result = await read_pdf(settings, pdf_file([*PDF_NAMES, *cells]), pdf_entry(wrap="around"))
    assert names(result) == [f"Center {n} for Children" for n in (1, 2, 3)]


async def test_the_trade_of_the_question_stands_first_on_a_row(settings: Settings) -> None:
    trades = {
        "541512": {"words": ["IT companies"], "where": {"type": "*IT*"}},
        "561612": {"words": ["security guard companies"], "where": {"type": "*Guards*"}},
    }
    held = adapter(settings, socrata([row(1, type="IT, Guards")], []), table(industries=trades))
    result = await call_adapter(held, SEARCH, {"industry": "security guard companies"})
    shown = [trade["words"] for trade in result.data["listings"][0]["industries"]]
    assert shown == ["security guard companies", "IT companies"]


async def test_a_card_can_start_with_a_bare_name_after_a_space(settings: Settings) -> None:
    lines: list[tuple[Any, ...]] = []
    for number, y in enumerate((700, 610, 520), 1):
        lines += [(40, y, f"EXAMPLE {number} AUTO SALES"), (40, y - 12, f"DL0{number}")]
        lines += [(40, y - 24, "1 MAIN ST"), (40, y - 36, f"\\(303\\) 555-010{number}")]
        # The makes stand after a space, but they are no card.
        lines += [(40, y - 58, "FRANCHISES: FORD")]
    plan = {
        "cards": [40],
        "starts_with": "^[A-Z]",
        "after_gap": True,
        "gap": 2.6,
        "fields": {
            "name": r"^([^|]*)",
            "number": r"\| (DL\d+)",
            "phone": r"\| (\(\d{3}\) \d{3}-\d{4})",
            "makes": r"FRANCHISES: (.*)$",
        },
    }
    entry = pdf_entry() | {
        "pdf": plan,
        "key_column": "number",
        "name_column": "name",
        "columns": {"phone": "phone", "services": "makes"},
        "always": ["name", "phone"],
    }
    result = await read_pdf(settings, pdf_file(lines), entry)
    assert [(x["name"], x["services"]) for x in result.data["listings"]] == [
        (f"EXAMPLE {number} AUTO SALES", ["FORD"]) for number in (1, 2, 3)
    ]


async def test_a_table_wider_than_the_paper(settings: Settings) -> None:
    left, right = [], [(40, 725, "PHONE")]
    for number in range(1, 9):
        y = 712 - 12 * number
        left += pdf_row(y, number, f"Firm{number} Motors")[:3]
        right.append((40, y + 1, f"303-555-010{number}"))
    names_left = [cell for cell in PDF_NAMES if cell[2] != "PHONE"]
    plan = pdf_entry(beside=True, starts_with=r"^\d+$")
    result = await read_pdf(settings, pdf_file([*names_left, *left], right), plan)
    assert [x["phone"] for x in result.data["listings"]] == [f"+1303555010{n}" for n in range(1, 9)]
    # Without the partner of a page, or with other heights, nobody knows whose phone it is.
    other = [(x, y + 5, text) for x, y, text in right]
    for pages in (([*names_left, *left],), ([*names_left, *left], other)):
        with pytest.raises(UpstreamError):
            await read_pdf(settings, pdf_file(*pages), plan)


async def test_text_that_a_viewer_does_not_show_is_no_row(settings: Settings) -> None:
    """Report tools draw the rows of every page on each page and show one strip of them."""
    rows = [cell for n in range(1, 9) for cell in pdf_row(700 - 12 * n, n, f"Firm{n} Motors")]
    hidden = [cell for n in (91, 92) for cell in pdf_row(400 - 12 * n / 10, n, "Hidden Motors")]
    strip = "0 550 612 200 re W n\n"
    content = pdf_file([*PDF_NAMES, *rows, *hidden], boxes=strip)
    result = await read_pdf(settings, content, pdf_entry())
    assert names(result) == [f"Firm{n} Motors" for n in range(1, 9)]


async def test_texts_on_top_of_each_other_stop_the_reading(settings: Settings) -> None:
    rows = [cell for n in range(1, 9) for cell in pdf_row(700 - 12 * n, n, f"Firm{n} Motors")]
    under = [cell for n in range(1, 9) for cell in pdf_row(700 - 12 * n, n + 10, f"Old{n} Motors")]
    with pytest.raises(UpstreamError):
        await read_pdf(settings, pdf_file([*PDF_NAMES, *rows, *under]), pdf_entry())


# Lists of one town or county


@pytest.mark.parametrize(
    ("region", "area", "place", "found"),
    [
        ("CA", ["San Diego County"], "Fresno, CA", "far"),
        ("CA", ["San Diego County"], "Chula Vista, CA", "inside"),
        ("CA", ["San Diego County"], "San Diego County, CA", "inside"),
        ("CA", ["San Diego County"], "Fresno County, CA", "far"),
        ("CA", ["San Diego County"], "92101", "inside"),
        ("CA", ["San Diego County"], "93701", "far"),
        # Just over the border of the county.
        ("CA", ["San Diego County"], "Temecula, CA", "near"),
        # A part of a city that no list of towns has may be anywhere.
        ("CA", ["San Diego County"], "La Jolla, CA", "unknown"),
        ("CA", ["San Diego County"], "California", "unknown"),
        ("AZ", ["Tucson"], "Phoenix, AZ", "far"),
        ("AZ", ["Scottsdale"], "Phoenix, AZ", "near"),
        ("NY", ["New York City"], "Brooklyn, NY", "inside"),
        ("NY", ["New York City"], "New York, NY", "inside"),
        ("NY", ["New York City"], "Buffalo, NY", "far"),
        ("TN", ["Davidson County"], "Nashville, TN", "inside"),
        ("LA", ["East Baton Rouge Parish"], "Baton Rouge, LA", "inside"),
        ("MN", ["Nowhere Town"], "Duluth, MN", "unknown"),
    ],
)
def test_how_far_a_local_list_is(region: str, area: list[str], place: str, found: str) -> None:
    entry = Directory.model_validate(table(regions=[region], area=area, all_in="region"))
    assert entry.nearness(parse_place(place)) == found
    assert entry.covers(parse_place(place)) is (found != "far")


def test_a_city_licenses_firms_from_further_away() -> None:
    held = table(regions=["CA"], area=["Los Angeles"])
    assert Directory.model_validate(held).nearness(parse_place("Ontario, CA")) == "near"
    there = Directory.model_validate(held | {"all_in": "region"})
    assert there.nearness(parse_place("Ontario, CA")) == "far"


async def test_a_list_of_a_far_town_is_named_and_not_read(settings: Settings) -> None:
    seen: list[str] = []
    towns = [
        table(id="ex-tucson", regions=["AZ"], area=["Tucson"], base="https://a.example.com"),
        table(id="ex-phoenix", regions=["AZ"], area=["Phoenix"], base="https://b.example.com"),
        table(id="ex-arizona", regions=["AZ"], base="https://c.example.com"),
    ]
    held = adapter(settings, socrata([row(1, city="PHOENIX", state="AZ")], seen), *towns)
    result = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "Phoenix, AZ"})
    assert [x["id"] for x in result.data["directories"]] == ["ex-phoenix", "ex-arizona"]
    assert result.data["lists_of_other_towns"] == ["ex-tucson"]
    assert any("too far from Phoenix, AZ" in note for note in result.data["notes"])
    named = await call_adapter(held, SEARCH, {"directories": ["ex-tucson"], "place": "Phoenix, AZ"})
    assert named.data["count"] == 1
    # Without a town every list of the state counts, the ones of a town last.
    asked = await call_adapter(held, SEARCH, {"industry": "electricians", "place": "Arizona"})
    assert asked.data["directories"][0]["id"] == "ex-arizona"
    assert "lists_of_other_towns" not in asked.data


async def test_a_list_of_one_county_answers_for_it_without_a_county_column(
    settings: Settings,
) -> None:
    held = table(regions=["CA"], area=["San Diego County"], all_in="region")
    columns = {k: v for k, v in held["columns"].items() if k != "address.region"}
    seen: list[str] = []
    rows = [row(1, city="VISTA", state="CA")]
    provider = adapter(settings, socrata(rows, seen), held | {"columns": columns})
    result = await call_adapter(
        provider, SEARCH, {"industry": "electricians", "place": "San Diego County, CA"}
    )
    assert result.data["count"] == 1 and result.data["complete"] is True
    assert "DIEGO" not in seen[0].upper()


def test_an_area_needs_one_state() -> None:
    with pytest.raises(ValidationError, match="exactly one region"):
        Directory.model_validate(table(regions=["AZ", "NM"], area=["Tucson"]))


def test_an_area_can_name_its_state_too() -> None:
    def around(region: str, *area: str) -> tuple[str, ...]:
        return Directory.model_validate(table(regions=[region], area=area)).around

    assert around("CA", "Long Beach, California", "Fresno, CA") == ("Long Beach", "Fresno")
    assert around("WA", "Lewis County, Washington") == ("Lewis County",)
    # Another state is a mistake, which the test below finds.
    assert around("WA", "Portland, Oregon") == ("Portland, Oregon",)
    assert around("VA", "Richmond city") == ("Richmond",)
    assert around("NY", "New York", "Yonkers") == ("New York City", "Yonkers")


def test_long_island_is_two_counties() -> None:
    entry = Directory.model_validate(table(regions=["NY"], area=["Long Island"]))
    assert entry.unknown_area() == []
    near = {name: entry.nearness(parse_place(name)) for name in ("Hempstead, NY", "Buffalo, NY")}
    assert near == {"Hempstead, NY": "inside", "Buffalo, NY": "far"}


def test_shipped_areas_are_known_towns_and_counties() -> None:
    lost = {entry.id: found for entry in directories().values() if (found := entry.unknown_area())}
    assert not lost


# Sites that take JSON, and files that come as the reply to a form


async def test_a_list_that_is_asked_for_with_json(settings: Settings) -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        seen.append(json.loads(request.content))
        start = seen[-1].get("start", 0)
        firms = [{"id": n, "name": f"Firm{n} Care LLC"} for n in range(3)]
        return httpx.Response(200, json={"total": 3, "data": firms[start : start + 2]})

    entry = cards(
        reader="json_list",
        key_column="id",
        name_column="name",
        columns={},
        pages={
            "rows": "data",
            "total": "total",
            "send": "json",
            "body": {"length": 2, "columns": [{"data": "name"}], "search": ""},
            "params": {"kind": ""},
            "next": "offset",
            "param": "start",
            "size": 2,
        },
    )
    held = adapter(settings, handler, entry)
    result = await call_adapter(held, SEARCH, {"directories": ["ex-movers"]})
    assert result.data["count"] == 3
    whole = {"length": 2, "columns": [{"data": "name"}], "search": "", "kind": ""}
    assert seen == [whole, whole | {"start": 2}]
    with pytest.raises(ValidationError, match="body needs send json"):
        Directory.model_validate(entry | {"pages": {"rows": "data", "body": {"a": 1}}})


async def test_the_reply_to_a_form_can_be_the_file(settings: Settings) -> None:
    replies = [b"number,company,city\n7,Firm7 Pharmacy LLC,Warwick\n", b"<html>Blocked</html>"]
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content.decode())
        return httpx.Response(200, content=replies[len(seen) - 1])

    entry = held_file(file_request={"form": {"prof": "Pharmacy", "type": ""}})
    result = await call_adapter(
        adapter(settings, handler, entry), SEARCH, {"directories": [entry["id"]]}
    )
    assert names(result) == ["Firm7 Pharmacy LLC"] and seen == ["prof=Pharmacy&type="]
    with pytest.raises(UpstreamError, match="not its file"):
        await call_adapter(
            adapter(settings, handler, entry), SEARCH, {"directories": [entry["id"]]}
        )


def held_file(**changes: Any) -> dict[str, Any]:
    held = table(
        reader="table_file",
        base="https://data.example.com/list.csv",
        columns={"address.city": "city"},
        active=[],
        companies_only=[],
        industries={"446110": {"words": ["pharmacies"]}},
        **changes,
    )
    del held["dataset"]
    return held


# Dates that move by themselves


async def test_a_moving_date_is_written_out_on_the_day(settings: Settings) -> None:
    seen: list[str] = []
    entry = table(
        active=[
            {"column": "issued", "op": "gte", "value": "{today-365}T00:00:00"},
            {"column": "season", "op": "in", "value": ["{year-1}-{year}", "{year}-{year+1}"]},
            {"column": "level", "op": "gte", "value": "{year-1:number}"},
        ],
        active_words={"changed": ["*-{yy-1}", "*-{yy}"]},
        not_words={"ends": "{year-2}-*"},
    )
    held = Directory.model_validate(entry)
    day = date(2026, 12, 26)
    assert [rule.value for rule in held.current(day)] == [
        "2025-12-26T00:00:00",
        ["2025-2026", "2026-2027"],
        2025,
    ]
    assert entries.moving_words(held.active_words, day) == {"changed": ("*-25", "*-26")}
    now = date.today()
    good = {"issued": f"{now}T00:00:00", "season": f"{now.year}-{now.year + 1}"}
    good |= {"level": str(now.year), "changed": f"02-JAN-{now:%y}", "ends": f"{now.year}-12"}
    provider = adapter(settings, socrata([row(1, **good)], seen), entry)
    result = await call_adapter(provider, SEARCH, {"industry": "electricians"})
    assert names(result) == ["Firm1 Electric LLC"]
    assert f"'{now - timedelta(days=365)}T00:00:00'" in seen[0] and "{" not in seen[0]
    assert f"'{now.year - 2}-" in seen[0]


@pytest.mark.parametrize("value", ["{next year}", "{year", "{today:number}", "{year}-1{:number}"])
def test_a_wrong_moving_date_is_refused(value: str) -> None:
    with pytest.raises(ValidationError, match="is no"):
        Directory.model_validate(table(active=[{"column": "x", "op": "eq", "value": value}]))


async def test_the_newest_year_of_a_map_layer(settings: Settings) -> None:
    plain = arcgis([row(1) | {"until": 1798675200000}], [])
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "outStatistics" in params:
            assert params["groupByFieldsForStatistics"] == "until"
            days = [(1798675200000, 4), (1767139200000, 9), (1735603200000, 10)]
            lines = [{"attributes": {"UNTIL": day, "N": count}} for day, count in days]
            return httpx.Response(200, json={"features": lines})
        if request.url.path.endswith("/query"):
            asked.append(params["where"])
            return plain(request)
        fields = [{"name": name, "type": "esriFieldTypeString"} for name in row(1)]
        fields += [{"name": "until", "type": "esriFieldTypeDate"}]
        return httpx.Response(200, json={"fields": fields, "maxRecordCount": 100})

    entry = arcgis_entry(newest="until") | {"active_until": None}
    await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "238210"})
    assert "until = DATE '2025-12-31'" in asked[0]


# The script that checks entries


@pytest.fixture(scope="module")
def checker() -> Any:
    path = Path(__file__).parents[2] / "scripts" / "check_industry_directories.py"
    spec = importlib.util.spec_from_file_location("check_industry_directories", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("changes", "fixed"),
    [
        ({"active": [{"column": "status", "value": "Active"}]}, 0),
        ({"active": [{"column": "issued", "op": "gte", "value": "2025-01-01"}]}, 1),
        ({"active": [{"column": "issued", "op": "gte", "value": "{today-365}"}]}, 0),
        ({"active": [{"column": "year", "op": "in", "value": ["2025", "2026"]}]}, 2),
        ({"active": [{"column": "code", "op": "in", "value": ["2026"]}]}, 0),
        ({"active_words": {"updated": ["*-25", "*-26"]}}, 2),
        ({"active_words": {"updated": ["*-{yy-1}", "*-{yy}"]}}, 0),
        ({"not_words": {"expiry": "31-Dec-25"}}, 1),
    ],
)
def test_the_checker_names_fixed_dates(checker: Any, changes: dict[str, Any], fixed: int) -> None:
    assert len(checker.fixed_dates(Directory.model_validate(table(**changes)))) == fixed


def test_no_shipped_list_is_held_to_a_fixed_date(checker: Any) -> None:
    assert not [e.id for e in directories().values() if checker.fixed_dates(e)]


@pytest.mark.parametrize(
    ("changes", "joined"),
    [
        ({}, False),
        # Many firms print two phones, and some have two licenses.
        ({"phone": "303-555-0101 303-555-0102"}, False),
        ({"phone": "303-555-0101 303-555-0102", "zip": "80202 80301"}, True),
        ({"company": "Alpha Electric LLC Beta Wiring LLC", "number": "EC01 EC02"}, True),
        ({"company": "Alpha Electric LLC dba Beta Inc", "zip": "80202 80301"}, False),
        ({"zip": "80202", "street": "1 Main St, Denver CO 80202-1234"}, False),
    ],
)
def test_the_checker_names_joined_firms(
    checker: Any, changes: dict[str, Any], joined: bool
) -> None:
    entry = Directory.model_validate(table())
    assert bool(checker.joined_firms(entry, [row(1) | changes])) is joined


async def test_one_named_sheet_and_a_table_beside_a_text(settings: Settings) -> None:
    book = Workbook()
    book.active.append(["About this file"])
    sheet = book.create_sheet("All")
    for line in (["number", "company", "city"], ["1", "Alpha Pharmacy LLC", "Denver"]):
        sheet.append(line)
    excel, packed = io.BytesIO(), io.BytesIO()
    book.save(excel)
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("license.txt", "Open licence")
        archive.writestr("firms.csv", "number,company,city\n1,Alpha Pharmacy LLC,Denver\n")

    async def found(content: bytes, **changes: Any) -> list[str]:
        held = adapter(
            settings, lambda _: httpx.Response(200, content=content), held_file(**changes)
        )
        return names(await call_adapter(held, SEARCH, {"industry": "pharmacies"}))

    assert await found(excel.getvalue(), sheet="All") == ["Alpha Pharmacy LLC"]
    assert await found(packed.getvalue()) == ["Alpha Pharmacy LLC"]
    with pytest.raises(UpstreamError, match="no longer has the sheet 'Other'. It has Sheet, All"):
        await found(excel.getvalue(), sheet="Other")
    with pytest.raises(ValidationError, match="one of sheet and every_sheet"):
        Directory.model_validate(held_file(sheet="All", every_sheet=True))


async def test_the_file_of_one_state_is_read_when_the_state_is_known(settings: Settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, text="number,company,city,state\n1,Alpha Mill LLC,Akron,OH\n")

    entry = held_file(state_file="https://data.example.com/list-{region}.csv") | {"regions": []}
    entry["columns"] = {"address.city": "city", "address.region": "state"}
    held = adapter(settings, handler, entry)
    for place in ("Akron, OH", "Ohio", None):
        options = {"industry": "pharmacies"} | ({"place": place} if place else {})
        result = await call_adapter(held, SEARCH, options)
        assert names(result) == ["Alpha Mill LLC"]
    # The file of the state is kept for the second question.
    assert asked == ["/list-OH.csv", "/list.csv"]
    with pytest.raises(ValidationError, match="needs {region}"):
        Directory.model_validate(entry | {"state_file": "https://data.example.com/list.csv"})


async def test_small_files_stay_and_large_ones_make_room(monkeypatch: pytest.MonkeyPatch) -> None:
    memory = readers.Memory(60.0)

    async def load(size: int) -> list[readers._File]:
        return [readers._File(b"x" * size)]

    for name, size in (("a", 40), ("b", 30), ("c", 20)):
        await memory.remember(name, lambda size=size: load(size))
    readers._keep_light(memory, 100)
    assert [*memory._kept] == ["a", "b", "c"]
    readers._keep_light(memory, 50)
    assert [*memory._kept] == ["b", "c"]
    readers._keep_light(memory, 1)
    assert [*memory._kept] == ["c"]


def test_letters_in_other_shapes_are_read_as_letters() -> None:
    class Font:
        encoding = {1: "/a.alt", 2: "/i.round", 3: "/period.round", 4: "/", 5: "x"}
        character_map: dict[str, str] = {}
        space_width, space_char = 250, " "

        def get_text_width(self, text: str) -> int:
            return 500

    held = "".join(letter for letter, _, _ in readers._letters(bytes([1, 2, 3, 4, 5]), Font()))
    assert held == "ai./x"


async def test_a_page_on_its_way_arrives_for_the_next_question(settings: Settings) -> None:
    asked: list[str] = []
    begun, go = asyncio.Event(), asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        begun.set()
        await go.wait()
        return page(*MEMBERS[:1])

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    reader = readers.HtmlCards(settings, http)
    entry = Directory.model_validate(cards())
    first = asyncio.create_task(reader._page(entry, "https://movers.example.com/one"))
    second = asyncio.create_task(reader._page(entry, "https://movers.example.com/two"))
    await begun.wait()
    for task in (second, first):
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    go.set()
    result = await reader._page(entry, "https://movers.example.com/one")
    # The page that was asked for is kept. The one that waited for its turn was never asked for.
    assert "Alpha Moving" in result.text and asked == ["/one"]
    await http.close()


async def test_json_rows_without_column_names(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        at = int(request.url.params.get("start", 0))
        made = [
            [f'<a href="/clubs/{n}">Firm {n} Moving</a>', "Sampletown, TX", 5]
            for n in range(at + 1, min(at + 2, 3) + 1)
        ]
        return httpx.Response(200, json={"recordsTotal": 3, "data": made})

    entry = cards(
        reader="json_list",
        key_column={"source": ["0"], "pattern": r'href="/clubs/(\d+)"'},
        name_column="0",
        columns={"address.city": {"source": ["1"], "pattern": r"^(.+), [A-Z]{2}$"}},
        pages={
            "rows": "data",
            "total": "recordsTotal",
            "next": "offset",
            "param": "start",
            "size": 2,
            "size_param": "length",
        },
    )
    held = adapter(settings, handler, entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert names(result) == ["Firm 1 Moving", "Firm 2 Moving", "Firm 3 Moving"]
    assert result.data["listings"][0]["address"]["city"] == "Sampletown"


TEXT_ROWS = {
    "row": r"^(?P<name>.+)\nPrequal Number: (?P<number>\d+)\n"
    r"(?P<street>.+)\n(?P<city>.+), [A-Z]{2} \d{5}$",
    "mark": r"^Prequal Number:",
}


def of_text(name: str, number: int) -> str:
    lines = (
        name,
        f"Prequal Number:   {number}",
        f"{number} Main St",
        "",
        "Sampletown, IL 60000",
        "",
    )
    return "\r\n".join(lines)


async def test_a_text_file_is_split_into_companies(settings: Settings) -> None:
    text = "Example list\r\n" + of_text("Alpha Paving LLC", 12) + of_text("Bravo & Sons Inc", 13)
    entry = held_file(text_rows=TEXT_ROWS) | {
        "columns": {"address.street": "street", "address.city": "city"},
        "name_column": "name",
    }

    async def read(sent: str) -> AdapterResult:
        held = adapter(settings, lambda request: httpx.Response(200, text=sent), entry)
        return await call_adapter(held, SEARCH, {"industry": "pharmacies"})

    result = await read(text)
    assert names(result) == ["Alpha Paving LLC", "Bravo & Sons Inc"]
    assert result.data["listings"][0]["address"] == {
        "street": "12 Main St",
        "city": "Sampletown",
    }
    # The same text on a web page.
    cells = "".join(
        f"<p><b>{name}</b><br>Prequal Number: {n}<br>{n} <i>Main</i> St<br>Example, IL 60000</p>"
        for name, n in (("Alpha Paving LLC", 12), ("Bravo &amp; Sons Inc", 13))
    )
    page_of_text = f"<!DOCTYPE html><html><script>var x = 1;</script><body>{cells}</body></html>"
    assert names(await read(page_of_text)) == ["Alpha Paving LLC", "Bravo & Sons Inc"]
    # A company that the expression misses, and a reply that is something else.
    with pytest.raises(UpstreamError, match="3 companies in its text and 2 could be read"):
        await read(text + "Charlie LLC\nPrequal Number: 14 (pending)\n")
    with pytest.raises(UpstreamError, match="not its file"):
        await read("<html><body>Please wait</body></html>")


async def test_places_of_a_map_file(settings: Settings) -> None:
    text = """<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2"><Document>
    <name>Drillers</name><Folder><name>Water wells</name>
    <Placemark><name>Alpha &amp; Sons Drilling</name>
      <description><![CDATA[1 Main St<br>Sampletown, OH 43001]]></description>
      <ExtendedData><Data name="number"><value>7</value></Data></ExtendedData>
      <Point><coordinates>-82.1,40.1,0</coordinates></Point></Placemark></Folder>
    </Document></kml>"""
    entry = held_file() | {
        "name_column": "name",
        "columns": {
            "address.street": {"source": ["description"], "pattern": r"^(.+?) \|"},
            "services": "folder",
        },
        "always": ["name"],
    }
    held = adapter(settings, lambda request: httpx.Response(200, text=text), entry)
    result = await call_adapter(held, SEARCH, {"industry": "pharmacies"})
    [found] = result.data["listings"]
    assert found["name"] == "Alpha & Sons Drilling" and found["services"] == ["Water wells"]
    assert found["address"]["street"] == "1 Main St" and found["id"].endswith(":7")
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE kml [<!ENTITY a "b">]><kml><Document>&a;</Document></kml>'
    )
    for wrong in ("<kml></kml>", bomb):
        held = adapter(settings, lambda request, sent=wrong: httpx.Response(200, text=sent), entry)
        with pytest.raises(UpstreamError, match="not its file"):
            await call_adapter(held, SEARCH, {"industry": "pharmacies"})


@pytest.mark.parametrize("how", ["plain", "quoted", "base64", "next"])
async def test_json_that_a_script_wraps(settings: Settings, how: str) -> None:
    data = json.dumps({"places": [{"slug": "a", "title": 'Alpha "A" Moving'}]})
    if how == "next":
        whole = json.dumps(f'5:{{"props":{data}}}')
        cut = whole.index("slug") + 2
        script = "".join(
            f"<script>self.__next_f.push([1,{piece}])</script>"
            for piece in (whole[:cut] + '"', '"' + whole[cut:])
        )
    else:
        coded = base64.b64encode(data.encode()).decode()
        held = {"plain": data, "quoted": json.dumps(data), "base64": f'"{coded}"'}[how]
        script = f"<script>window.map.data1 = {held};</script>"
    entry = cards(
        reader="json_list",
        key_column="slug",
        name_column="title",
        columns={},
        always=["name"],
        pages={
            "rows": "places",
            "script_after": '"props":' if how == "next" else r"map\.data1\s*=\s*",
        },
    )
    held_adapter = adapter(settings, lambda request: httpx.Response(200, text=script), entry)
    result = await call_adapter(held_adapter, SEARCH, {"industry": "movers"})
    assert names(result) == ['Alpha "A" Moving']
    broken = adapter(settings, lambda request: httpx.Response(200, text="<p>Wait</p>"), entry)
    with pytest.raises(UpstreamError, match="without its company list"):
        await call_adapter(broken, SEARCH, {"industry": "movers"})


async def test_a_list_behind_a_form_with_hidden_fields(settings: Settings) -> None:
    sent: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, text='<form id="f"><input type="hidden" name="__VIEWSTATE" value="abc"></form>'
            )
        sent.append(parse_qs(request.content.decode()))
        return page(MEMBERS[len(sent) - 1])

    pages = {
        "rows": "div.card",
        "frame": "div.list",
        "send": "form",
        "page_form": "form#f",
        "params": {"group": "{type}"},
        "each": {"type": {"Retailer": "10", "Maker": "4"}},
    }
    held = adapter(settings, handler, cards(pages=pages))
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert [(s["__VIEWSTATE"], s["group"]) for s in sent] == [(["abc"], ["10"]), (["abc"], ["4"])]
    assert names(result) == ["Alpha Moving", "Bravo Van Lines"]


async def test_a_page_in_wide_letters(settings: Settings) -> None:
    text = '<?xml version="1.0"?><Root><WC><c Id="7" CompanyName1="Alpha Moving"/></WC></Root>'
    entry = cards(
        key_column="@id",
        name_column="@companyname1",
        columns={},
        always=["name"],
        pages={"rows": "c", "frame": "wc"},
    )
    sent = httpx.Response(200, content=text.encode("utf-16"))
    held = adapter(settings, lambda request: sent, entry)
    assert names(await call_adapter(held, SEARCH, {"industry": "movers"})) == ["Alpha Moving"]


def test_letters_printed_as_one_are_two() -> None:
    class Font:
        encoding = {1: "Fair", 2: "\ufb01", 3: "eld"}
        character_map: dict[str, str] = {}
        space_width, space_char = 250, " "

        def get_text_width(self, text: str) -> int:
            return 500

    held = "".join(letter for letter, _, _ in readers._letters(bytes([1, 2, 3]), Font()))
    assert held == "Fairfield"


async def test_json_rows_that_are_one_text(settings: Settings) -> None:
    rows: list[Any] = ["1001|Alpha Moving, Inc.| |Sampletown ", "1002|Bravo Van Lines|x|Otherville"]
    entry = cards(
        reader="json_list",
        key_column="0",
        name_column="1",
        columns={"address.city": "3"},
        pages={"rows": "0.values", "row_divider": "|", "send": "json", "body": {"id": 7}},
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"id": 7}
        return httpx.Response(200, json=[{"values": rows}])

    result = await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "movers"})
    assert names(result) == ["Alpha Moving, Inc.", "Bravo Van Lines"]
    assert result.data["listings"][0]["address"]["city"] == "Sampletown"
    rows[1] = {"id": 1002}
    with pytest.raises(UpstreamError, match="without rows"):
        await call_adapter(adapter(settings, handler, entry), SEARCH, {"industry": "movers"})


async def test_two_lists_at_one_address_do_not_mix(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        number = json.loads(request.content)["report"]
        return httpx.Response(200, json=[{"id": number, "name": f"Firm {number} Moving"}])

    def one(number: int) -> dict[str, Any]:
        return cards(
            id=f"ex-{number}",
            reader="json_list",
            key_column="id",
            name_column="name",
            columns={},
            always=["name"],
            pages={"send": "json", "body": {"report": number}},
        )

    held = adapter(settings, handler, one(1), one(2))
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert sorted(names(result)) == ["Firm 1 Moving", "Firm 2 Moving"]


async def test_a_frame_that_every_page_has_does_not_hide_a_block(settings: Settings) -> None:
    pages = {
        "rows": "div.card",
        "frame": "main, body",
        "each": {"region": {"CO": "co", "UT": "ut"}},
        "params": {"state": "{region}"},
    }
    menu = "".join(f'<a href="/{n}">Page {n}</a>' for n in range(12))

    async def read(body: str) -> AdapterResult:
        sent = f"<html><body>{body}</body></html>"
        held = adapter(settings, lambda request: httpx.Response(200, text=sent), cards(pages=pages))
        return await call_adapter(held, SEARCH, {"industry": "movers", "place": "Utah"})

    assert (await read(f"{menu}<p>Nobody in Utah.</p>")).data["listings"] == []
    for wrong in ("<h1>You have been blocked</h1>", menu + '<input type="password">'):
        with pytest.raises(UpstreamError, match="without its company list"):
            await read(wrong)


async def test_a_posted_list_with_a_web_page_for_each_company(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json=[{"id": 7, "name": "Alpha Moving"}])
        assert request.url.path == "/detail/7"
        return httpx.Response(
            200,
            text='<h1>Alpha Moving</h1><a href="tel:3035550101">Call</a><p class="units">23</p>',
        )

    entry = cards(
        reader="json_list",
        key_column="id",
        name_column="name",
        columns={},
        always=["name"],
        pages={"send": "json", "body": {"kind": 1}},
        item={
            "url": "https://movers.example.com/detail/{key}",
            "html": True,
            "columns": {"name": "h1", "phone": "a[href^='tel:']@href", "size.units": ".units"},
        },
    )
    held = adapter(settings, handler, entry)
    assert names(await call_adapter(held, SEARCH, {"industry": "movers"})) == ["Alpha Moving"]
    found = (await call_adapter(held, GET, {"id": "ex-movers:7"})).data["listing"]
    assert found["phone"] == "+13035550101" and found["size"]["units"] == 23


async def test_a_cut_off_sign_loses_no_company(settings: Settings) -> None:
    text = """<div class="list"><div class="card"><h3>Alpha</h3><p>It&#<a href="/member/1">x</a></p>
    </div><div class="card"><h3>Bravo &#38; Sons</h3><a href="/member/2">more</a></div></div>"""
    held = adapter(settings, lambda request: httpx.Response(200, text=text), cards())
    result = await call_adapter(held, SEARCH, {"industry": "movers"})
    assert names(result) == ["Alpha", "Bravo & Sons"]


# Two lists of one site, short town names, blank cells and groups of another trade


async def test_two_lists_of_one_visitor_do_not_get_the_file_of_the_other(
    settings: Settings,
) -> None:
    """The site keeps one file for a visitor: the last one that was asked for."""
    held = {"kind": ""}
    posts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            held["kind"] = parse_qs(request.content.decode())["kind"][0]
            posts.append(held["kind"])
            return httpx.Response(200, json={"file": "/roster.csv"})
        name = "company" if held["kind"] == "banks" else "lender"
        return httpx.Response(200, text=f"number,{name},city\n1,The {held['kind']},Denver\n")

    def entry(kind: str, name: str) -> dict[str, Any]:
        asked = {"form": {"kind": kind}, "path": "file"}
        return held_file(id=f"ex-{kind}", name_column=name, file_request=asked)

    both = adapter(settings, handler, entry("banks", "company"), entry("lenders", "lender"))
    result = await call_adapter(both, SEARCH, {"directories": ["ex-banks", "ex-lenders"]})
    assert sorted(names(result)) == ["The banks", "The lenders"]
    assert sorted(posts) == ["banks", "lenders"]


async def test_a_file_without_a_column_is_not_kept(settings: Settings) -> None:
    replies = ["number,other,city\n1,Alpha,Denver\n", "number,company,city\n1,Alpha,Denver\n"]
    held = adapter(settings, lambda _: httpx.Response(200, text=replies.pop(0)), held_file())
    with pytest.raises(UpstreamError, match="without the column 'company'"):
        await call_adapter(held, SEARCH, {"industry": "pharmacies"})
    assert names(await call_adapter(held, SEARCH, {"industry": "pharmacies"})) == ["Alpha"]


@pytest.mark.parametrize("asked", ["Port St. Lucie, FL", "Port Saint Lucie, FL"])
async def test_saint_mount_and_fort_are_short_or_whole(settings: Settings, asked: str) -> None:
    text = "number,company,city\n1,A LLC,PORT ST LUCIE\n2,B LLC,Port Saint Lucie\n3,C LLC,Lucie\n"
    held = adapter(settings, lambda _: httpx.Response(200, text=text), held_file(regions=["FL"]))
    result = await call_adapter(held, SEARCH, {"industry": "pharmacies", "place": asked})
    assert names(result) == ["A LLC", "B LLC"]
    for one, other in (("Ft. Worth", "FORT WORTH"), ("Mt Vernon", "Mount Vernon")):
        assert entries.same_name(one) == entries.same_name(other)
        assert other.title() in spellings(one)
    assert entries.town_spellings("Rocky Mount") == ["Rocky Mount"]


async def test_a_site_is_asked_for_each_way_to_write_a_town(settings: Settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["town"])
        found = asked[-1] == "Saint Marys"
        return httpx.Response(200, json=[{"id": 1, "name": "Alpha Moving"}] if found else [])

    pages = {"filters": {"city": "town"}, "max_per_call": 4}
    given = {"key_column": "id", "name_column": "name", "columns": {}, "pages": pages}
    entry = cards(reader="json_list", country="US", regions=["KS"], **given)
    held = adapter(settings, handler, entry)
    result = await call_adapter(held, SEARCH, {"industry": "movers", "place": "St. Marys, KS"})
    assert names(result) == ["Alpha Moving"]
    assert asked == ["St. Marys", "Saint Marys", "St Marys"]
    await call_adapter(held, SEARCH, {"industry": "movers", "place": "Topeka, KS"})
    assert asked[3:] == ["Topeka"]


@pytest.mark.parametrize("zips", ["zip", {"source": ["zip"], "pattern": r"^(\d{5})"}])
async def test_a_blank_state_is_the_one_of_the_zip_code(settings: Settings, zips: Any) -> None:
    text = "number,company,city,state,zip\n1,A LLC,Salem,,26426\n2,B LLC,Salem,WV,26426\n"
    text += "3,C LLC,Salem,,97301\n4,D LLC,Salem,OR,26426\n"
    columns = {"address.city": "city", "address.region": "state", "address.postal_code": zips}
    entry = held_file(regions=[]) | {"columns": columns}
    held = adapter(settings, lambda _: httpx.Response(200, text=text), entry)
    result = await call_adapter(held, SEARCH, {"industry": "pharmacies", "place": "Salem, WV"})
    assert names(result) == ["A LLC", "B LLC"]


async def test_a_backslash_before_an_apostrophe_is_dropped(settings: Settings) -> None:
    text = "number,company,city\n1,Alpha\\'s Market,Denver\n"
    held = adapter(settings, lambda _: httpx.Response(200, text=text), held_file())
    asked = {"industry": "pharmacies", "query": "alpha's"}
    assert names(await call_adapter(held, SEARCH, asked)) == ["Alpha's Market"]


async def test_one_table_out_of_a_zip_with_several(settings: Settings) -> None:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as archive:
        archive.writestr("csv/systems.csv", "number,total\n1,2\n")
        archive.writestr("csv/outlets.csv", "number,company,city\n1,Alpha,Denver\n")
    entry = held_file(in_zip=r"outlet.*\.csv$")
    found = adapter(settings, lambda _: httpx.Response(200, content=held.getvalue()), entry)
    assert names(await call_adapter(found, SEARCH, {"industry": "pharmacies"})) == ["Alpha"]
    two = adapter(settings, lambda _: httpx.Response(200, content=held.getvalue()), held_file())
    with pytest.raises(UpstreamError, match="2 tables"):
        await call_adapter(two, SEARCH, {"industry": "pharmacies"})


async def test_an_advertisement_in_a_pdf_does_not_stop_the_list(settings: Settings) -> None:
    good = [*PDF_NAMES, *pdf_row(700, 1, "Alpha Motors LLC"), *pdf_row(688, 2, "Beta Cars Inc")]
    advert = [(40, 700 - 12 * n, text) for n in range(8) for text in ("Buy", "Sell")]
    result = await read_pdf(settings, pdf_file(good, advert), pdf_entry(on_pages="^LICENSE"))
    assert [x["name"] for x in result.data["listings"]] == ["Alpha Motors LLC", "Beta Cars Inc"]
    with pytest.raises(UpstreamError, match="could not be taken out"):
        await read_pdf(settings, pdf_file(good, advert), pdf_entry())


@pytest.mark.parametrize("name", ["each.group", ".kind", "td:nth-of-type(2)", "h3", "li@class"])
def test_a_trade_that_stands_on_a_row_is_not_sent(name: str) -> None:
    trade = {"484210": {"words": ["movers"], "where": {name: "Mover"}}}
    pages = cards()["pages"] | {"each": {"group": {"A": "a"}}}
    with pytest.raises(ValidationError, match="trades_on_row"):
        Directory.model_validate(cards(industries=trade, pages=pages))
    Directory.model_validate(cards(industries=trade, pages=pages | {"trades_on_row": True}))
    trade["484210"]["where"] = {"category[EMS]": "1"}
    Directory.model_validate(cards(industries=trade, pages=pages))


def test_the_checker_names_broken_selectors(checker: Any) -> None:
    columns = {"address.region": "div:has(.a h2", "phone": "a[href^='tel:']@href"}
    [told] = checker.broken_selectors(Directory.model_validate(cards(columns=columns)))
    assert told.startswith("'div:has(.a h2' is no CSS selector")
    assert not checker.broken_selectors(Directory.model_validate(cards()))


async def test_a_list_about_another_state_waits(settings: Settings) -> None:
    near = held_list("near")
    away = held_list("away", mostly=["NH"], columns=COLUMNS | {"phone": "phone"})
    held = adapter(settings, socrata([row(1)], []), near, away)
    asked = {"industry": "electricians", "place": "Colorado"}
    result = await call_adapter(held, SEARCH, asked)
    assert [x["id"] for x in result.data["directories"]] == ["near"]
    assert result.data["other_directories"] == ["away"] and result.data["complete"] is False
    assert "mainly about another state" in " ".join(result.data["notes"])
    result = await call_adapter(
        held, SEARCH, {"industry": "electricians", "place": "New Hampshire"}
    )
    assert [x["id"] for x in result.data["directories"]] == ["away", "near"]
    alone = adapter(settings, socrata([row(1)], []), away)
    assert names(await call_adapter(alone, SEARCH, asked)) == ["Firm1 Electric LLC"]


@pytest.mark.parametrize(
    ("trade", "words", "asked", "fits"),
    [
        ("812", ["hair salons", "barbers"], "cemeteries", False),
        ("7139", ["gyms"], "ski resorts", False),
        ("812", ["personal services"], "cemeteries", True),
        ("238", ["specialty contractors"], "roofers", True),
        ("236", ["general contractors"], "home improvement contractors", True),
        ("722", ["restaurants", "caterers"], "caterers", True),
    ],
)
async def test_a_wide_group_with_the_name_of_another_trade_is_only_named(
    settings: Settings, trade: str, words: list[str], asked: str, fits: bool
) -> None:
    entry = table(industries={trade: {"words": words}})
    held = adapter(settings, socrata([row(1)], []), entry)
    if fits:
        assert names(await call_adapter(held, SEARCH, {"industry": asked}))
        return
    with pytest.raises(InvalidOptions, match="nearby trade") as caught:
        await call_adapter(held, SEARCH, {"industry": asked})
    assert [*caught.value.details["related_directories"]] == ["ex-electricians"]


def test_australian_states_that_mean_nothing_else() -> None:
    place = parse_place("Geelong, VIC")
    assert (place.country, place.region, place.city) == ("AU", "VIC", "Geelong")
    assert parse_place("Seattle, WA").country == "US"


async def test_the_checker_asks_for_many_places_of_a_file(checker: Any, settings: Settings) -> None:
    rows = [f"{n},Firm{n} LLC,Town{n},{'WV' if n == 1 else ''},26426" for n in range(1, 41)]
    text = "\n".join(["number,company,city,state,zip", *rows])
    columns = {"address.city": "city", "address.region": "state", "address.postal_code": "zip"}

    async def told(**changes: Any) -> list[str]:
        given = held_file(**changes) | {"columns": columns}
        held = adapter(settings, lambda _: httpx.Response(200, text=text), given)
        entry = held._entries()["ex-electricians"]
        result = await checker.check(held, entry, checker.Checks(places=True))
        return list(result.problems)

    assert await told(regions=["WV"]) == []
    # The firms are in another state than the entry says.
    assert "other states than regions names" in " ".join(await told(regions=["CO"]))
    # Here the state of the ZIP code is not used for the question, so most rows are lost.
    columns["address.postal_code"] = {"source": ["zip"], "pattern": r"(\d{5})$"}  # type: ignore
    assert "asked by city: 19 of 20 rows did not come back" in await told(regions=[])
