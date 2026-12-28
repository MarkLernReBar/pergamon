"""X6: a page is never the whole market, and the next page is offered exactly while one exists.

Real adapters answer through the real gateway. Each test follows the calls that the answer names,
as a caller would.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from test_joint_registers import SEARCH, Desk, directories, register, row, table

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.allbiz import AllBizAdapter
from pergamon.providers.directories import BBBAdapter, YellowPagesAdapter
from pergamon.providers.opendata import CKANAdapter, GBIFAdapter, SocrataAdapter
from pergamon.providers.portals import PortalAdapter, Publisher
from pergamon.research import RecordCall, RecordsRequest

ASKED = {"industry": "pool contractors", "place": "Loveland, CO"}


async def follow(desk: Desk, capability: str, **options: Any) -> list[Any]:
    """Every answer of read_records from the first call on, by its own next_call."""
    call: RecordCall | None = RecordCall(
        provider=desk.provider, capability=capability, options=options
    )
    answers = []
    while call is not None:
        assert len(answers) < 12, "The pages never end"
        read = await desk.research.read(RecordsRequest(calls=[call], limit=20), "test")
        answers.append(read)
        call = read.sources[0].next_call
    return answers


def titles(answers: list[Any]) -> list[str]:
    return [record.title for read in answers for one in read.sources for record in one.records]


# Industry directories

CHECKED_HERE = {"reader": "ckan", "sql": False, "not_searchable": ["city"]}


def simple_search(rows: list[dict[str, Any]], broken: set[int] | None = None) -> Any:
    """A publisher that cannot filter. It sends its rows in order."""

    def site(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("offset", 0))
        if start in (broken or set()):
            return httpx.Response(503)
        end = start + int(request.url.params["limit"])
        result = {"records": rows[start:end], "total": len(rows)}
        return httpx.Response(200, json={"success": True, "result": result})

    return site


async def test_x6_a_match_far_down_the_list_is_reached_by_next_call(settings: Settings) -> None:
    """The first call reads its most rows without a match. That is no empty register."""
    rows = [row(n, city="Pueblo") for n in range(12_000)] + [row(12_000)]
    desk = directories(settings, simple_search(rows), register(**CHECKED_HERE))
    first, *others = answers = await follow(desk, SEARCH, **ASKED)
    assert first.record_count == 0 and others
    told = first.sources[0].limitations
    assert "No row on this page fits, and there is more to read" in told
    assert "next_call goes on" in told
    assert titles(answers) == ["Example12000 Pools LLC"]
    # The number of rows that were not checked yet is no number of firms in the place.
    full = await desk.execute(SEARCH, **ASKED)
    [source] = full.data["directories"]  # type: ignore[index,call-overload]
    assert source["rows_to_check"] == 12_001 and "publisher_total" not in source
    assert full.page and full.page.total is None


async def test_x6_a_failed_page_in_the_middle_is_asked_again(settings: Settings) -> None:
    broken = {2}
    rows = [row(n) for n in range(5)]
    good = table(rows)

    def site(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("$offset", 0))
        return httpx.Response(503) if start in broken else good(request)

    desk = directories(settings, site, register())
    first = await desk.execute(SEARCH, **ASKED, limit=2)
    options = {**ASKED, "limit": 2, "cursor": first.page and first.page.next_cursor}
    status, short = await desk.short(SEARCH, **options)
    assert status == "failed" and short.error and short.error.retryable
    # The failure is not kept, and the same call goes on where it stopped.
    broken.clear()
    rest = await follow(desk, SEARCH, **options)
    assert titles(rest) == ["Example2 Pools LLC", "Example3 Pools LLC", "Example4 Pools LLC"]


async def test_x6_a_new_edition_between_two_pages_does_not_mix_in(settings: Settings) -> None:
    """The register adds a yearly copy of all its rows. The second page stays in the first one."""
    editions = [("2025", 5)]
    seen: list[str] = []
    good = table([row(n) for n in range(5)])

    def site(request: httpx.Request) -> httpx.Response:
        if "$group" in request.url.params:
            lines = [{"newest": year, "total": str(count)} for year, count in editions]
            return httpx.Response(200, json=lines)
        seen.append(request.url.params.get("$where", ""))
        return good(request)

    desk = directories(settings, site, register(newest="edition"))
    first = await desk.execute(SEARCH, **ASKED, limit=2)
    editions.insert(0, ("2026", 5))
    seen.clear()
    rest = await follow(
        desk, SEARCH, **ASKED, limit=2, cursor=first.page and first.page.next_cursor
    )
    assert len(titles(rest)) == 3 and seen and all("'2025'" in where for where in seen)


async def test_x6_one_name_in_two_states_stays_two_companies(settings: Settings) -> None:
    rows = [row(1, company="Example Pools LLC"), row(2, company="Example Pools LLC", state="OH")]
    desk = directories(settings, table(rows), register(regions=["CO", "OH"], country="US"))
    asked = {"industry": "pool contractors", "place": "Loveland"}
    full = await desk.execute(SEARCH, **asked)
    found = full.data["listings"]  # type: ignore[index,call-overload]
    assert [one["address"]["region"] for one in found] == ["CO", "OH"]
    assert not any("possible_matches" in one for one in found)
    _, short = await desk.short(SEARCH, **asked)
    assert "Loveland can be in more than one state" in str(short.limitations)
    assert len({one.id for one in short.records}) == 2


async def test_x6_one_firm_of_two_lists_is_marked_and_not_joined(settings: Settings) -> None:
    good = table([row(1, street="4 Example Rd", zip="80537")])
    columns = {**register()["columns"], "address.postal_code": "zip"}
    two = register(id="ex-second", base="https://two.example.com", columns=columns)
    desk = directories(settings, good, register(columns=columns), two)
    _, short = await desk.short(SEARCH, **ASKED)
    first, second = short.records
    assert first.facts["possible_matches"] == [second.identifiers["listing_id"]]
    assert "Check them before you count companies" in str(short.limitations)


async def test_x6_a_whole_state_and_a_city_are_told_apart(settings: Settings) -> None:
    seen: list[str] = []
    good = table([row(1), row(2, city="Pueblo")])

    def site(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("$where", ""))
        return good(request)

    desk = directories(settings, site, register())
    await desk.execute(SEARCH, industry="pool contractors", place="Colorado")
    assert not any("LOVELAND" in where.upper() for where in seen)
    seen.clear()
    await desk.execute(SEARCH, **ASKED)
    assert seen and all("LOVELAND" in where.upper() for where in seen)


# General directories


def yellow(count: int, start: int = 0, link: str = "") -> str:
    cards = "".join(
        f'<div class="result"><a class="business-name" href="/loveland-co/mip/example-{n}">'
        f"Example {n}</a></div>"
        for n in range(start, start + count)
    )
    return f"<html><body>{cards}{link}</body></html>"


def bbb(count: int, start: int = 0, link: str = "") -> str:
    cards = "".join(
        '<div class="result-card"><h3 class="result-business-name">'
        f'<a href="/us/co/loveland/profile/pools/example-{n}">Example {n}</a></h3></div>'
        for n in range(start, start + count)
    )
    return f"<html><body>{cards}{link}</body></html>"


def allbiz(count: int, start: int = 0, link: str = "") -> str:
    cards = "".join(
        '<li class="x__resultRow"><a class="x__bizName" '
        f'href="https://www.allbiz.com/business/example-{n}">Example {n}</a></li>'
        for n in range(start, start + count)
    )
    return f'<html><body><div class="x__countBand">14 Results</div>{cards}{link}</body></html>'


GENERAL = [
    (YellowPagesAdapter, yellow, "page"),
    (BBBAdapter, bbb, "page"),
    (AllBizAdapter, allbiz, "p"),
]


@pytest.mark.parametrize(("build", "cards", "key"), GENERAL)
async def test_x6_a_cut_page_says_so(settings: Settings, build: Any, cards: Any, key: str) -> None:
    """A page holds 14 listings and the default limit is 10. The next page starts at the 15th."""
    link = f'<a href="/search?{key}=2">Next</a>'
    desk = Desk(settings, build, lambda _: httpx.Response(200, text=cards(14, link=link)))
    full = await desk.execute("businesses.search", query="pools")
    assert full.data["count"] == 10  # type: ignore[index,call-overload]
    assert full.data["truncated"] is True  # type: ignore[index,call-overload]
    assert full.data["on_this_page"] == 14  # type: ignore[index,call-overload]
    # Going on would lose four listings.
    assert full.page is None or full.page.next_cursor is None
    _, short = await desk.short("businesses.search", query="pools")
    assert "holds 14 listings and limit kept 10" in str(short.limitations)


@pytest.mark.parametrize(("build", "cards", "key"), GENERAL)
async def test_x6_linked_pages_are_followed_to_the_end(
    settings: Settings, build: Any, cards: Any, key: str
) -> None:
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.params.get(key) == "2":
            text = cards(4, 10, f'<a href="/search?{key}=1">Previous</a>')
        else:
            text = cards(10, 0, f'<a href="/search?{key}=2">Next</a>')
        return httpx.Response(200, text=text)

    answers = await follow(Desk(settings, build, site), "businesses.search", query="pools")
    assert titles(answers) == [f"Example {n}" for n in range(14)]
    assert "has more pages" in answers[0].sources[0].limitations


@pytest.mark.parametrize("total", [12, 14])
async def test_x6_pages_with_a_count_and_no_links_are_read_to_the_end(
    settings: Settings, total: int
) -> None:
    """The count alone says that more is there. The page after the last one is empty."""

    def site(request: httpx.Request) -> httpx.Response:
        start = 4 * (int(request.url.params.get("p", 1)) - 1)
        text = allbiz(max(0, min(4, total - start)), start)
        return httpx.Response(200, text=text.replace("14 Results", f"{total} Results"))

    answers = await follow(Desk(settings, AllBizAdapter, site), "businesses.search", query="pools")
    assert titles(answers) == [f"Example {n}" for n in range(total)]
    assert all(not read.sources[0].error for read in answers)


async def test_x5_a_first_page_with_a_count_and_no_listings_is_no_empty_result(
    settings: Settings,
) -> None:
    desk = Desk(settings, AllBizAdapter, lambda _: httpx.Response(200, text=allbiz(0)))
    with pytest.raises(UpstreamError, match="could not be read"):
        await desk.execute("businesses.search", query="pools")


# Tables


def portal(platform: str) -> Any:
    held = Publisher(
        base=f"https://{platform}.example.org",
        name="Example",
        country="United States",
        platform=platform,  # type: ignore[arg-type]
        sample="abcd-1234",
    )
    return lambda http: PortalAdapter(http, held)


async def test_x6_pages_of_a_table_come_in_one_order(settings: Settings) -> None:
    """A table without an order can send a row twice and skip another one."""
    seen: list[str | None] = []

    def site(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("$order"))
        return httpx.Response(200, json=[{"a": "1"}])

    desk = Desk(settings, portal("socrata"), site)
    await desk.execute("records.query", dataset_id="abcd-1234")
    await desk.execute("records.query", dataset_id="abcd-1234", order_by="a")
    assert seen == [":id", "`a` ASC NULL LAST,:id"]


async def test_x6_a_view_without_row_ids_can_still_be_read(settings: Settings) -> None:
    def site(request: httpx.Request) -> httpx.Response:
        if ":id" in request.url.params.get("$order", ""):
            return httpx.Response(400, json={"message": "No such column: :id"})
        return httpx.Response(200, json=[{"a": "1"}])

    desk = Desk(settings, portal("socrata"), site)
    full = await desk.execute("records.query", dataset_id="abcd-1234")
    assert full.data["count"] == 1  # type: ignore[index,call-overload]
    assert "no row IDs" in full.data["note"]  # type: ignore[index,call-overload]


def ckan(pages: dict[int, list[dict[str, Any]]], total: int) -> Any:
    def site(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "package_show" in request.url.path:
            held = {
                "id": "pools",
                "name": "pools",
                "title": "Pools",
                "resources": [{"id": "res-1", "name": "Pools", "datastore_active": True}],
            }
            return httpx.Response(200, json={"success": True, "result": held})
        if "sql" in request.url.path:
            return httpx.Response(403, json={"success": False})
        rows = pages.get(int(params.get("offset", 0)), [])
        result = {"records": rows, "total": total, "fields": [{"id": "a"}]}
        return httpx.Response(200, json={"success": True, "result": result})

    return site


async def test_x6_a_table_that_was_read_in_part_is_partial(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The portal cannot run the filter, and only the first rows were read."""
    monkeypatch.setattr("pergamon.providers.portals._SCAN_LIMIT", 2)
    monkeypatch.setattr("pergamon.providers.portals._SCAN_PAGE", 2)
    desk = Desk(settings, portal("ckan"), ckan({0: [{"a": "x1"}, {"a": "y"}]}, total=900))
    filters = [{"column": "a", "op": "contains", "value": "x"}]
    status, short = await desk.short("records.query", dataset_id="pools", filters=filters)
    assert len(short.records) == 1 and status == "partial"
    assert "Only part of the table was read" in str(short.limitations)
    assert short.page and short.page.total is None


async def test_x6_a_short_page_of_a_longer_table_goes_on(settings: Settings) -> None:
    """Some portals send fewer rows than asked and still count more."""
    pages = {0: [{"a": "1"}, {"a": "2"}], 2: [{"a": "3"}]}
    desk = Desk(settings, portal("ckan"), ckan(pages, total=3))
    answers = await follow(desk, "records.query", dataset_id="pools", limit=5)
    assert titles(answers) == ["a = 1", "a = 2", "a = 3"]


async def test_x6_an_offset_past_the_end_is_no_empty_table(settings: Settings) -> None:
    desk = Desk(settings, portal("ckan"), ckan({}, total=3))
    status, short = await desk.short("records.query", dataset_id="pools", offset=10)
    assert status == "empty" and short.next_call is None
    assert "past the last row" in str(short.limitations)


async def test_x6_the_end_of_what_a_portal_shows_is_said(settings: Settings) -> None:
    """Opendatasoft pages through 10,000 rows, and this table holds more."""

    def site(request: httpx.Request) -> httpx.Response:
        rows = [{"a": str(n)} for n in range(5)]
        return httpx.Response(200, json={"total_count": 12_000, "results": rows})

    desk = Desk(settings, portal("opendatasoft"), site)
    _, short = await desk.short("records.query", dataset_id="pools", offset=9_995)
    assert short.next_call is None
    assert "10,000" in str(short.limitations) and "12,000" in str(short.limitations)


async def test_x6_columns_that_were_not_searched_are_named(settings: Settings) -> None:
    """# stands for every number in a column name, and only so many are searched."""

    def site(request: httpx.Request) -> httpx.Response:
        if "/api/views/" in request.url.path:
            names = [{"fieldName": f"owner_{n}"} for n in range(1, 31)]
            return httpx.Response(200, json={"columns": names})
        return httpx.Response(200, json=[{"owner_1": "x"}])

    desk = Desk(settings, portal("socrata"), site)
    filters = [{"column": "owner_#", "op": "eq", "value": "x"}]
    status, short = await desk.short("records.query", dataset_id="abcd-1234", filters=filters)
    assert "30 columns fit #" in str(short.limitations) and status == "partial"


# Configured catalogs


def catalog(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "socrata_sites": {"ex": "https://socrata.example.org"},
            "ckan_sites": {"ex": "https://ckan.example.org"},
        }
    )


CATALOGS = [
    (SocrataAdapter, "datasets.search", "limit", "offset", {"site": "ex"}),
    (CKANAdapter, "packages.search", "rows", "start", {"site": "ex"}),
    (CKANAdapter, "datastore.search", "limit", "offset", {"site": "ex", "resource_id": "res"}),
    (GBIFAdapter, "species.search", "limit", "offset", {"query": "oak"}),
]


@pytest.mark.parametrize(("build", "capability", "size", "at", "options"), CATALOGS)
async def test_x6_catalog_pages_end_and_skip_nothing(
    settings: Settings, build: Any, capability: str, size: str, at: str, options: dict[str, Any]
) -> None:
    """The publisher sends three rows at most, counts five and has nothing after them."""
    settings = catalog(settings)
    rows = [{"id": f"r{n}", "key": n, "name": f"r{n}"} for n in range(5)]
    last = 5

    def site(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get(at, 0))
        held = rows[start : min(start + 3, last)]
        body = {"results": held, "records": held, "count": 5, "total": 5, "resultSetSize": 5}
        body["endOfRecords"] = start + len(held) >= 5
        return httpx.Response(200, json=body | {"success": True, "result": body})

    def adapter(http: HttpGateway) -> Any:
        return build(http) if build is GBIFAdapter else build(settings, http)

    desk = Desk(settings, adapter, site)
    options = {**options, size: 4}
    first = await desk.execute(capability, **options)
    assert first.page and first.page.next_cursor == "3"
    second = await desk.execute(capability, **{**options, at: 3})
    assert second.page and second.page.next_cursor is None
    # A count that is too high does not make an endless chain of empty pages.
    last = 3
    empty = await desk.execute(capability, **{**options, at: 3, size: 5})
    assert empty.page and empty.page.next_cursor is None


async def test_x6_no_page_is_offered_that_the_option_refuses(settings: Settings) -> None:
    held = {"results": [{"key": 1}], "count": 90_000_000, "endOfRecords": False}
    desk = Desk(settings, GBIFAdapter, lambda _: httpx.Response(200, json=held))
    full = await desk.execute("occurrences.search", offset=100_000, limit=1)
    assert full.page and full.page.next_cursor is None
    assert "100,000" in full.data["note"]  # type: ignore[index,call-overload]


async def test_x6_a_plain_socrata_query_has_an_order(settings: Settings) -> None:
    settings = catalog(settings)
    seen: list[str | None] = []

    def site(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params.get("$order"))
        return httpx.Response(200, json=[{"a": "1"}])

    desk = Desk(settings, lambda http: SocrataAdapter(settings, http), site)
    key = {"site": "ex", "dataset_id": "abcd-1234"}
    await desk.execute("records.query", **key)
    await desk.execute("records.query", **key, select="a, b")
    # A count or a group has no row ID, and an order of the caller stays as it is.
    await desk.execute("records.query", **key, select="count(*) as total")
    await desk.execute("records.query", **key, order="a")
    assert seen == [":id", ":id", None, "a"]
