from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import sqlite3
import zipfile
from collections.abc import Callable
from datetime import date, timedelta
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
        ("jane.doe@example.com", False),
        ("smith@gmail.com", False),
        ("not an address", False),
    ],
)
def test_only_company_mailboxes_are_kept(address: str, kept: bool) -> None:
    assert (listings.company_email(address, "Firm1 Electric LLC", None) is not None) is kept


def test_a_surname_in_the_company_name_is_not_a_company_mailbox() -> None:
    assert listings.company_email("smith@gmail.com", "Smith Movers", None) is None
    assert listings.company_email("smithmovers@gmail.com", "Smith Movers", None)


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
        for industry in entry.industries.values():
            for words in industry.words:
                assert matched_industries(entry, asked_industry(words))[0], (entry.id, words)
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
        {"newest": "export_date", "reader": "data_fair"},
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
        ("pool builders", "238990", ["sign installers"], 1),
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
        ("lawyers", "541110", ["law firms"], 2),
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
    parts = readers.table_parts(Directory.model_validate(entry), asked)
    return " AND ".join(held._sql(node) for node in parts.values())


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
    assert [listing["email"] for listing in result.data["listings"]] == [mails[0]]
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


async def test_only_the_newest_copy_counts(settings: Settings) -> None:
    seen: list[str] = []
    rows = [row(1, copy="2026-02")]
    plain = socrata(rows, seen)

    def handler(request: httpx.Request) -> httpx.Response:
        if "max(" in request.url.params["$select"]:
            return httpx.Response(200, json=[{"newest": "2026-02"}])
        return plain(request)

    held = adapter(settings, handler, table(newest="copy"))
    result = await call_adapter(held, SEARCH, {"industry": "electricians"})
    assert "`copy` = '2026-02'" in seen[0] and result.data["count"] == 1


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
