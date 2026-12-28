"""X1: a register row without a website stays a company, and no other page stands in as its site.

The real adapters answer through the real gateway and the short records that agents read.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest
from pydantic import BaseModel

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import (
    AdapterResult,
    CapabilityDescriptor,
    ExecuteRequest,
    ExecuteResponse,
    ProviderDescriptor,
)
from pergamon.errors import UpstreamError
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.primitives import Organization
from pergamon.providers import company_sites
from pergamon.providers import industry_directories as listings
from pergamon.providers import industry_directory_readers as readers
from pergamon.providers.allbiz import AllBizAdapter
from pergamon.providers.base import SourceAdapter
from pergamon.providers.directories import BBBAdapter, YellowPagesAdapter
from pergamon.providers.industry_directory_entries import Directory, merge_entries
from pergamon.providers.industry_directory_entries import directories as shipped_entries
from pergamon.providers.sales_sources import FmcsaCensusAdapter
from pergamon.registry import ProviderRegistry
from pergamon.research import (
    RecordCall,
    RecordsRequest,
    Research,
    SourceResult,
    _compact,
    _listing_limits,
)

Handler = Callable[[httpx.Request], httpx.Response]
SEARCH = "listings.search"


class Desk:
    """One provider behind the gateway, read whole and read as short records."""

    def __init__(self, settings: Settings, build: Callable[[HttpGateway], Any], site: Handler):
        http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
        adapter = build(http)
        self.provider = adapter.provider_id
        registry = ProviderRegistry([adapter])
        self.gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
        self.research = Research(registry, self.gateway, 10)

    async def execute(self, capability: str, **options: Any) -> ExecuteResponse:
        request = ExecuteRequest(provider=self.provider, capability=capability, options=options)
        return await self.gateway.execute(request, request_id="test")

    async def short(self, capability: str, **options: Any) -> tuple[str, SourceResult]:
        call = RecordCall(provider=self.provider, capability=capability, options=options)
        read = await self.research.read(RecordsRequest(calls=[call], limit=20), "test")
        return read.status, read.sources[0]


def register(**changes: Any) -> dict[str, Any]:
    return {
        "id": "ex-pools",
        "name": "Example pool contractor register",
        "publisher": "Example State Board",
        "homepage": "https://data.example.com/d/abcd-1234",
        "kind": "license_register",
        "country": "US",
        "regions": ["CO"],
        "industries": {"238990": {"words": ["pool contractors"]}},
        "reader": "socrata",
        "base": "https://data.example.com",
        "dataset": "abcd-1234",
        "key_column": "number",
        "name_column": "company",
        "columns": {
            "address.street": "street",
            "address.city": "city",
            "address.region": "state",
            "website": "site",
            "license.number": "number",
            "license.status": "status",
            "license.issued": "issued",
            "license.expires": "expires",
        },
        "limits": "Only companies with a license.",
        **changes,
    }


def row(number: int, **changes: Any) -> dict[str, Any]:
    return {
        "number": f"P-{number}",
        "company": f"Example{number} Pools LLC",
        "city": "Loveland",
        "state": "CO",
        "status": "Active",
        "issued": "2019-04-02T00:00:00.000",
        "expires": "2027-06-30T00:00:00.000",
        **changes,
    }


def table(rows: list[dict[str, Any]]) -> Handler:
    def answer(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "count(*)" in params["$select"]:
            return httpx.Response(200, json=[{"total": str(len(rows))}])
        start = int(params.get("$offset", 0))
        return httpx.Response(200, json=rows[start : start + int(params["$limit"])])

    return answer


def directories(settings: Settings, site: Handler, *entries: dict[str, Any]) -> Desk:
    held = merge_entries({"test": [Directory.model_validate(entry) for entry in entries]})
    return Desk(
        settings,
        lambda http: listings.IndustryDirectoriesAdapter(settings, http, entries=lambda: held),
        site,
    )


async def test_x1_a_register_row_without_a_website_survives_with_its_provenance(
    settings: Settings,
) -> None:
    desk = directories(settings, table([row(1, street="4 Example Rd")]), register())
    asked = {"industry": "pool contractors", "place": "Loveland, CO"}
    full = await desk.execute(SEARCH, **asked)
    [listing] = full.data["listings"]  # type: ignore[index,call-overload]
    assert "website" not in listing and "domain" not in listing
    assert listing["license"] == {
        "number": "P-1",
        "status": "Active",
        "issued": "2019-04-02",
        "expires": "2027-06-30",
    }
    [source] = full.data["directories"]  # type: ignore[index,call-overload]
    assert source["id"] == listing["directory"]
    assert source["publisher"] == "Example State Board"
    assert source["homepage"] == "https://data.example.com/d/abcd-1234"

    [company] = full.primitives
    assert company.kind == "organization" and company.website is None
    assert company.attributes["publisher"] == "Example State Board"
    assert company.attributes["address"]["city"] == "Loveland"  # type: ignore[index,call-overload]

    status, short = await desk.short(SEARCH, **asked)
    assert status == "complete" and short.status == "ok"
    [record] = short.records
    assert record.title == "Example1 Pools LLC"
    assert record.identifiers == {"listing_id": "ex-pools:P-1", "license_number": "P-1"}
    assert record.url == listing["source_url"]
    assert record.facts["license"] == listing["license"]
    assert record.facts["publisher"] == "Example State Board"
    assert record.facts["location"] == "4 Example Rd, Loveland, CO, US"
    assert "website" not in record.facts
    assert "have no website" in str(short.limitations)
    # The record names the call that reads it again.
    assert record.detail and record.detail.options == {"id": "ex-pools:P-1"}
    again = await desk.gateway.execute(record.detail, request_id="again")
    assert again.data["listing"] == listing  # type: ignore[index,call-overload]


@pytest.mark.parametrize(
    ("printed", "website", "page"),
    [
        ("www.example1pools.com", "https://www.example1pools.com", None),
        # A shop that a site builder hosts under the name of the firm is the firm's own site.
        ("https://example1.wixsite.com/pools", "https://example1.wixsite.com/pools", None),
        (
            "https://sites.google.com/view/example1-pools",
            "https://sites.google.com/view/example1-pools",
            None,
        ),
        ("squareup.com/store/example1", "https://squareup.com/store/example1", None),
        ("https://fb.com/example1", None, "https://fb.com/example1"),
        ("https://g.page/example1", None, "https://g.page/example1"),
        ("https://www.tripadvisor.com/x1", None, "https://www.tripadvisor.com/x1"),
        # Pages about the firm on a review site, a social network and the directory itself.
        ("https://www.yelp.com/biz/example1", None, "https://www.yelp.com/biz/example1"),
        ("facebook.com/example1pools", None, "https://facebook.com/example1pools"),
        ("https://data.example.com/firm/1", None, "https://data.example.com/firm/1"),
        # Text that is no address at all.
        ("none", None, None),
    ],
)
async def test_x1_only_a_site_of_the_company_is_its_website(
    settings: Settings, printed: str, website: str | None, page: str | None
) -> None:
    desk = directories(settings, table([row(1, site=printed)]), register())
    full = await desk.execute(SEARCH, industry="pool contractors")
    [listing] = full.data["listings"]  # type: ignore[index,call-overload]
    assert (listing.get("website"), listing.get("web_page")) == (website, page)
    assert full.primitives[0].website == website  # type: ignore[union-attr]
    _, short = await desk.short(SEARCH, industry="pool contractors")
    assert short.records[0].facts.get("website") == website
    assert short.records[0].facts.get("web_page") == page
    # A search for firms with a website does not count a page of another site as one.
    needed = await desk.execute(SEARCH, industry="pool contractors", needs=["website"])
    assert needed.data["count"] == (website is not None)  # type: ignore[index,call-overload]
    # Both answers say that a row was set aside for that, and how to see it.
    _, short = await desk.short(SEARCH, industry="pool contractors", needs=["website"])
    for told in (str(needed.data["notes"]), str(short.limitations)):  # type: ignore[index,call-overload]
        assert ("lacks a fact you asked for (website)" in told) == (website is None)
        assert ("Leave needs out" in told) == (website is None)


async def test_x1_many_firms_with_only_a_social_page_are_no_changed_layout(
    settings: Settings,
) -> None:
    rows = [row(n, site=f"facebook.com/example{n}pools") for n in range(1, 9)]
    desk = directories(settings, table(rows), register(always=["name", "website"]))
    full = await desk.execute(SEARCH, industry="pool contractors")
    assert full.data["count"] == 8  # type: ignore[index,call-overload]


async def test_x1_a_row_without_a_place_is_not_counted_as_another_place(
    settings: Settings,
) -> None:
    """The register gives no city for one firm, so nobody can say that it is elsewhere."""

    def site(request: httpx.Request) -> httpx.Response:
        rows = [row(1), row(2, city=None), row(3, city="Pueblo")]
        result = {"records": rows, "total": len(rows)}
        return httpx.Response(200, json={"success": True, "result": result})

    desk = directories(settings, site, register(reader="ckan", sql=False, not_searchable=["city"]))
    full = await desk.execute(SEARCH, industry="pool contractors", place="Loveland, CO")
    assert [one["name"] for one in full.data["listings"]] == [  # type: ignore[index,call-overload]
        "Example1 Pools LLC"
    ]
    [source] = full.data["directories"]  # type: ignore[index,call-overload]
    assert source["left_out"] == {"another place": 1, "no place on the row": 1}


async def test_x1_a_failed_directory_shows_in_the_short_records(settings: Settings) -> None:
    good = table([row(1)])

    def site(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if request.url.host == "two.example.com" else good(request)

    two = register(id="ex-second", name="Second register", base="https://two.example.com")
    desk = directories(settings, site, register(), two)
    status, short = await desk.short(SEARCH, industry="pool contractors")
    assert len(short.records) == 1
    assert status == "partial" and short.incomplete
    assert "Could not read ex-second" in str(short.limitations)


# General directories


def yellow_card(number: int, link: str) -> str:
    return (
        f'<div class="result"><a class="business-name" href="/loveland-co/mip/example-{number}">'
        f'Example {number}</a><a class="track-visit-website" href="{link}">Website</a></div>'
    )


async def test_x1_yellow_pages_links_to_other_platforms_are_no_website(settings: Settings) -> None:
    own, yelp = "https://example1pools.com", "https://www.yelp.com/biz/example2"
    page = yellow_card(1, own) + yellow_card(2, yelp)
    desk = Desk(settings, YellowPagesAdapter, lambda _: httpx.Response(200, text=page))
    full = await desk.execute("businesses.search", query="pools")
    rows = full.data["businesses"]  # type: ignore[index,call-overload]
    assert [one["website"] for one in rows] == [own, None]
    assert [one["web_page"] for one in rows] == [None, yelp]
    _, short = await desk.short("businesses.search", query="pools")
    assert [one.facts.get("website") for one in short.records] == [own, None]
    assert short.records[1].facts["web_page"] == yelp


@pytest.mark.parametrize(
    ("url", "website", "page"),
    [
        ("https://www.example1pools.com/", "https://www.example1pools.com/", None),
        ("https://www.allbiz.com/business/example_1i-555", None, None),
        ("https://www.facebook.com/example1", None, "https://www.facebook.com/example1"),
    ],
)
async def test_x1_the_allbiz_profile_is_no_website(
    settings: Settings, url: str, website: str | None, page: str | None
) -> None:
    """The structured data of a directory page often gives the page itself as the address."""
    business = {"@type": "LocalBusiness", "name": "Example 1 Pools", "url": url}
    text = f'<script type="application/ld+json">{json.dumps(business)}</script>'
    desk = Desk(settings, AllBizAdapter, lambda _: httpx.Response(200, text=text))
    profile = "https://www.allbiz.com/business/example_1i-555"
    full = await desk.execute("profiles.get", url=profile)
    held = full.data["business"]  # type: ignore[index,call-overload]
    assert (held["website"], held["web_page"]) == (website, page)
    assert full.primitives[0].url == profile
    assert full.primitives[0].website == website  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("link", "website", "page"),
    [
        ("https://www.example1pools.com/", "https://www.example1pools.com/", None),
        ("https://www.facebook.com/example1", None, "https://www.facebook.com/example1"),
    ],
)
async def test_x1_the_bbb_link_to_a_social_page_is_no_website(
    settings: Settings, link: str, website: str | None, page: str | None
) -> None:
    business = {"@type": "LocalBusiness", "name": "Example 1 Pools"}
    text = (
        f'<script type="application/ld+json">{json.dumps(business)}</script>'
        f'<a href="{link}">Visit Website</a>'
    )
    desk = Desk(settings, BBBAdapter, lambda _: httpx.Response(200, text=text))
    url = "https://www.bbb.org/us/co/loveland/profile/pools/example-1-0805-1"
    full = await desk.execute("profiles.get", url=url)
    held = full.data["business"]  # type: ignore[index,call-overload]
    assert (held["website"], held["web_page"]) == (website, page)


async def test_x1_one_listing_read_again_keeps_what_its_directory_leaves_out(
    settings: Settings,
) -> None:
    """A register that marks its current rows also says when one is no longer current."""
    entry = register(active_until={"source": ["expires"]})
    desk = directories(settings, table([row(1, expires="2020-06-30T00:00:00.000")]), entry)
    _, short = await desk.short("listings.get", id="ex-pools:P-1")
    assert short.records[0].facts["publisher"] == "Example State Board"
    assert "no longer marks this row as current" in str(short.limitations)
    assert "Only companies with a license." in str(short.limitations)


async def test_x1_rows_that_were_not_read_are_told_by_every_provider(settings: Settings) -> None:
    """The catalogs count the rows they left out. The short records must not hide that."""
    cards = yellow_card(1, "https://example1pools.com") + '<div class="result">Broken</div>'
    desk = Desk(settings, YellowPagesAdapter, lambda _: httpx.Response(200, text=cards))
    _, short = await desk.short("businesses.search", query="pools")
    assert "1 listings on this page could not be read" in str(short.limitations)
    body = {"items": [{"identifier": "a", "title": "A"}, 7]}
    noted = {"note": "1 of 2 rows in the list could not be read and are left out."}
    desk = Desk(settings, lambda _: Plain(body | noted), lambda _: httpx.Response(500))
    _, short = await desk.short("things.search")
    assert short.limitations == noted["note"]


class PlainOptions(BaseModel):
    query: str = "pools"


class Plain(SourceAdapter):
    """A source without a rule of its own in the short records."""

    provider_id = "plain"

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        search = CapabilityDescriptor(
            id="things.search", summary="Things", input_model=PlainOptions
        )
        return ProviderDescriptor(
            id="plain",
            name="Plain",
            description="Things",
            homepage="https://example.org",
            license="Example",
            attribution="Example",
            capabilities=(search,),
        )

    async def execute(self, capability_id: str, options: BaseModel, *, request_id: str) -> Any:
        return AdapterResult(data=self.data, source_urls=["https://example.org"])


# Counts of other registers keep what they mean


async def test_x3_a_short_fleet_record_keeps_kind_and_ownership(settings: Settings) -> None:
    """30 power units with 4 owned and 26 leased trucks are no 30 owned trucks."""
    settings = settings.model_copy(update={"socrata_app_token": "free-token"})
    cells = {"power_units": "30", "truck_units": "30", "owntruck": "4", "trmtruck": "26"}
    carrier = {"dot_number": "9", "legal_name": "EXAMPLE HAULERS", "status_code": "A", **cells}
    updated = {"last-modified": "Fri, 25 Dec 2026 06:10:38 GMT"}
    desk = Desk(
        settings,
        lambda http: FmcsaCensusAdapter(settings, http),
        lambda _: httpx.Response(200, json=[carrier], headers=updated),
    )
    _, short = await desk.short("carriers.search", state="OH")
    facts = short.records[0].facts
    assert (facts["power_units"], facts["total_trucks"], facts["straight_trucks"]) == (30, 30, 30)
    owned = facts["equipment"]["straight_trucks"]  # type: ignore[index,call-overload]
    assert (owned["owned"], owned["term_leased"], owned["trip_leased"]) == (4, 26, None)
    assert "does not mean zero" in str(facts["counts_note"])
    assert short.limitations


@pytest.mark.parametrize(
    ("provider", "said"),
    [
        ("fmcsa-fleets", {"power_units": 5, "measures_not_given": ["straight_trucks"]}),
        ("fmcsa-safer", {"power_units": "5", "counts_note": "No kinds of vehicle."}),
        (
            "rental-managers",
            {
                "role": "owner",
                "count_is": "a floor",
                "register": "Example register",
                "place": "Example City",
                "units_in_register": 40,
                "units_missing_for": 3,
                "match": "name holds these words",
            },
        ),
        ("rental-managers", {"owner": "Example Homes LLC", "units": 9, "units_are_for": "A block"}),
        ("rental-managers", {"licensing_state": "OR"}),
    ],
)
def test_x8_a_short_count_keeps_its_qualification(provider: str, said: dict[str, Any]) -> None:
    item = Organization(
        id="x", provider=provider, title="Example", name="Example", attributes={**said, "other": 1}
    )
    call = RecordCall(provider=provider, capability="any.search", options={})
    assert _compact(call, item).facts == said


async def test_x4_a_site_that_was_read_in_part_is_partial(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The home page answered and the page about the firm did not."""
    monkeypatch.setattr(company_sites, "_GAP", 0.0)
    text = "<p>We care for your home.</p>" * 40

    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            return httpx.Response(200, html=f"<a href='/about-us'>About us</a>{text}")
        return httpx.Response(404 if "robots" in request.url.path else 403)

    desk = Desk(settings, lambda http: company_sites.build_adapters(settings, http)[0], site)
    full = await desk.execute("claims.read", domain="acme.example")
    status, short = await desk.short("claims.read", domain="acme.example")
    assert full.data["notes"][0] in str(short.limitations)  # type: ignore[index,call-overload]
    assert full.data["status"] == "partly_read"  # type: ignore[index,call-overload]
    assert short.incomplete and status == "partial"


def test_x1_the_limits_of_many_lists_stay_short_and_say_so() -> None:
    lists = [{"name": f"List {n}", "returned": 1, "limits": f"Only kind {n}."} for n in range(5)]
    text, _ = _listing_limits({"directories": lists, "notes": []})
    assert text and "List 0: Only kind 0." in text and "List 3" not in text
    assert "2 more lists leave something out too." in text


# Two lists with one name


async def test_x2_no_phone_is_borrowed_from_a_shop_in_another_city(settings: Settings) -> None:
    """Shops of one chain share the name and the website. Each city has its own number."""
    phone = {**register()["columns"], "phone": "phone"}
    shops = {
        "data.example.com": row(1, company="Example Pools", site="example-pools.example.org"),
        "two.example.com": row(
            2,
            company="Example Pools",
            site="example-pools.example.org",
            city="Pueblo",
            phone="303-555-0101",
        ),
    }

    def site(request: httpx.Request) -> httpx.Response:
        return table([shops[request.url.host]])(request)

    two = register(id="ex-second", name="Second", base="https://two.example.com", columns=phone)
    desk = directories(settings, site, register(columns=phone), two)
    full = await desk.execute(SEARCH, industry="pool contractors")
    rows = {one["directory"]: one for one in full.data["listings"]}  # type: ignore[index,call-overload]
    assert "from_other_lists" not in rows["ex-pools"]
    # In one city the same two signs are enough.
    shops["two.example.com"]["city"] = "Loveland"
    desk = directories(settings, site, register(columns=phone), two)
    full = await desk.execute(SEARCH, industry="pool contractors")
    rows = {one["directory"]: one for one in full.data["listings"]}  # type: ignore[index,call-overload]
    assert rows["ex-pools"]["from_other_lists"]["phone"]["matched_on"] == ["name", "website"]


async def test_x1_a_page_of_the_publisher_is_named_for_what_it_is(settings: Settings) -> None:
    """The store page on the site of a brand can be the only page that a store has."""
    page = "https://data.example.com/stores/1"
    desk = directories(settings, table([row(1, site=page)]), register(kind="dealer_locator"))
    full = await desk.execute(SEARCH, industry="pool contractors")
    assert full.data["listings"][0]["web_page"] == page  # type: ignore[index,call-overload]
    [told] = [n for n in full.data["notes"] if "web_page" in n]  # type: ignore[index,call-overload]
    assert "the publisher's own site" in told and "can be the only page" in told
    assert "It is not the company's own site" not in told


async def test_x1_a_row_that_fails_on_its_name_is_not_said_to_lack_a_fact(
    settings: Settings,
) -> None:
    def site(request: httpx.Request) -> httpx.Response:
        result = {"records": [row(1), row(2)], "total": 2}
        return httpx.Response(200, json={"success": True, "result": result})

    desk = directories(settings, site, register(reader="ckan", sql=False))
    asked = {"industry": "pool contractors", "query": "Example2", "needs": ["website"]}
    full = await desk.execute(SEARCH, **asked)
    [source] = full.data["directories"]  # type: ignore[index,call-overload]
    assert source["left_out"] == {"another name": 1, "without a fact you asked for": 1}
    assert "1 row fits otherwise" in str(full.data["notes"])  # type: ignore[index,call-overload]


# A count that fails beside rows that were read well


@pytest.mark.parametrize(
    "broken",
    [
        httpx.Response(500),
        httpx.Response(403, json={"message": "Not now"}),
        httpx.Response(200, text='[{"total": '),
        httpx.Response(200, json=[{"total": "many"}]),
    ],
)
async def test_x5_rows_survive_a_count_that_fails(
    settings: Settings, broken: httpx.Response
) -> None:
    good, state = table([row(n) for n in range(1, 6)]), {"broken": True, "rows": 0}

    def site(request: httpx.Request) -> httpx.Response:
        counting = "count(*)" in request.url.params["$select"]
        state["rows"] += not counting
        return broken if counting and state["broken"] else good(request)

    desk = directories(settings, site, register())
    asked = {"industry": "pool contractors", "limit": 5}
    full = await desk.execute(SEARCH, **asked)
    assert full.data["count"] == 5  # type: ignore[index,call-overload]
    [source] = full.data["directories"]  # type: ignore[index,call-overload]
    assert "publisher_total" not in source and source["status"] == "read"
    assert "did not count its rows" in str(full.data["notes"])  # type: ignore[index,call-overload]
    assert full.provenance.failed_reads and full.partial
    status, short = await desk.short(SEARCH, **asked)
    assert status == "partial"
    assert len(short.records) == 5 and not short.error
    assert "did not count its rows" in str(short.limitations)
    # Such an answer is not kept, so the same call can complete it.
    state["broken"], state["rows"] = False, 0
    whole = await desk.execute(SEARCH, **asked)
    assert not whole.provenance.failed_reads and not whole.partial and state["rows"] == 1
    [source] = whole.data["directories"]  # type: ignore[index,call-overload]
    assert source["publisher_total"] == 5


async def test_x5_a_count_that_never_comes_in_time_does_not_stop_the_cache(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A large table is too slow to count every time, so asking again brings nothing more."""

    async def never(*_: Any) -> dict[str, Any]:
        await asyncio.sleep(60)
        return {}

    monkeypatch.setattr(readers, "_COUNT_SECONDS", 0.01)
    monkeypatch.setattr(readers.Socrata, "_line", never)
    desk = directories(settings, table([row(n) for n in range(1, 6)]), register())
    asked = {"industry": "pool contractors", "limit": 5}
    full = await desk.execute(SEARCH, **asked)
    assert "did not count its rows" in str(full.data["notes"])  # type: ignore[index,call-overload]
    assert not full.provenance.failed_reads and not full.partial
    assert (await desk.execute(SEARCH, **asked)).provenance.cache_hit


async def test_x5_no_rows_and_no_count_is_an_error(settings: Settings) -> None:
    def site(request: httpx.Request) -> httpx.Response:
        counting = "count(*)" in request.url.params["$select"]
        return httpx.Response(500) if counting else httpx.Response(200, json=[])

    desk = directories(settings, site, register())
    with pytest.raises(UpstreamError, match="HTTP 500"):
        await desk.execute(SEARCH, industry="pool contractors")


def _map_layer(request: httpx.Request) -> httpx.Response:
    """A map service that answers a failed count with status 200."""
    params = request.url.params
    if not request.url.path.endswith("/query"):
        fields = [
            {"name": name, "type": "esriFieldTypeString"}
            for name in ("number", "company", "street", "city", "state", "site", "status")
        ]
        fields += [{"name": name, "type": "esriFieldTypeDate"} for name in ("issued", "expires")]
        edited = {"lastEditDate": 1_700_000_000_000, "dataLastEditDate": 1_690_000_000_000}
        return httpx.Response(200, json={"fields": fields, "editingInfo": edited})
    if params.get("returnCountOnly"):
        return httpx.Response(200, json={"error": {"code": 400, "message": "Busy"}})
    held = row(1) | {"issued": 1_554_163_200_000, "expires": None}
    return httpx.Response(200, json={"features": [{"attributes": held}]})


def _french_table(request: httpx.Request) -> httpx.Response:
    if request.url.params.get("limit") == "0":
        return httpx.Response(500)
    return httpx.Response(200, json={"results": [row(1)], "total_count": 1})


def _fair_table(request: httpx.Request) -> httpx.Response:
    if request.url.params.get("size") == "0":
        return httpx.Response(500)
    return httpx.Response(200, json={"results": [row(1)], "total": 1})


LAYER = {"base": "https://data.example.com/arcgis/rest/services/P/FeatureServer", "dataset": "0"}


@pytest.mark.parametrize(
    ("site", "changes"),
    [
        (_map_layer, {"reader": "arcgis", **LAYER}),
        (_french_table, {"reader": "opendatasoft"}),
        (_fair_table, {"reader": "data_fair"}),
    ],
)
async def test_x5_every_table_reader_keeps_rows_without_their_count(
    settings: Settings, site: Handler, changes: dict[str, Any]
) -> None:
    people = [{"column": "company", "op": "not_null"}]
    desk = directories(settings, site, register(companies_only=people, **changes))
    full = await desk.execute(SEARCH, industry="pool contractors")
    assert full.data["count"] == 1  # type: ignore[index,call-overload]
    assert full.provenance.failed_reads and full.partial
    assert "did not count" in str(full.data["notes"])  # type: ignore[index,call-overload]


def _records(name: str, count: str) -> Callable[[list[dict[str, Any]]], Any]:
    return lambda rows: {name: rows, count: len(rows)}


def _ckan(rows: list[dict[str, Any]]) -> Any:
    return {"success": True, "result": {"records": rows, "total": len(rows)}}


@pytest.mark.parametrize(
    ("reply", "changes"),
    [
        (lambda rows: rows, {}),
        (_ckan, {"reader": "ckan"}),
        (_ckan, {"reader": "ckan", "sql": False}),
        (_records("results", "total_count"), {"reader": "opendatasoft"}),
        (_records("results", "total"), {"reader": "data_fair"}),
        (_records("results", "count"), {"reader": "dkan"}),
    ],
    ids=["socrata", "ckan_sql", "ckan", "opendatasoft", "data_fair", "dkan"],
)
async def test_x5_rows_without_any_asked_column_are_no_clean_empty(
    settings: Settings, reply: Callable[[list[dict[str, Any]]], Any], changes: dict[str, Any]
) -> None:
    """A notice in the place of rows is a failed read. A row with blanks only is not."""
    sent = [{"_id": 1, "message": "Down for maintenance"}]

    def site(request: httpx.Request) -> httpx.Response:
        # A count that comes beside the rows is right.
        asked = str(request.url)
        counting = "count(*)" in asked or "count%28*%29" in asked
        return httpx.Response(200, json=reply([{"total": len(sent)}] if counting else sent))

    desk = directories(settings, site, register(**changes))
    with pytest.raises(UpstreamError, match="without its columns"):
        await desk.execute(SEARCH, directories=["ex-pools"])
    sent[:] = [row(1), {":id": "row-1", "_id": 2}]
    full = await desk.execute(SEARCH, directories=["ex-pools"])
    assert full.data["count"] == 1  # type: ignore[index,call-overload]
    sent[:] = [{":updated_at": "2026-01-02T00:00:00.000Z", "_id": 2}]
    blank = await desk.execute(SEARCH, directories=["ex-pools"], limit=9)
    assert blank.data["count"] == 0 and not blank.partial  # type: ignore[index,call-overload]


# The second address of a portal


@pytest.mark.parametrize("rows", [[], [row(1)]])
async def test_x5_an_answer_from_the_newer_address_is_whole(
    settings: Settings, rows: list[dict[str, Any]]
) -> None:
    """A portal refuses the older address and answers the same question at the newer one."""
    asked: list[str] = []

    def site(request: httpx.Request) -> httpx.Response:
        asked.append(request.method)
        if request.method == "GET":
            return httpx.Response(429)
        counting = "count(*)" in json.loads(request.content)["query"]
        return httpx.Response(200, json=[{"total": str(len(rows))}] if counting else rows)

    settings = settings.model_copy(update={"socrata_app_token": "invented"})
    desk = directories(settings, site, register())
    full = await desk.execute(SEARCH, industry="pool contractors")
    assert full.data["count"] == len(rows)  # type: ignore[index,call-overload]
    assert full.provenance.failed_reads == 0 and not full.partial
    status, short = await desk.short(SEARCH, industry="pool contractors")
    assert (status, short.incomplete) == ("complete" if rows else "empty", False)
    before = len(asked)
    assert (await desk.execute(SEARCH, industry="pool contractors")).provenance.cache_hit
    assert len(asked) == before


# How old a row is


async def test_x7_the_day_a_portal_wrote_a_row_comes_with_it(settings: Settings) -> None:
    seen: list[str] = []
    written = row(1) | {":updated_at": "2024-10-09T20:05:39.000Z"}

    def site(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["$select"])
        return table([written])(request)

    desk = directories(settings, site, register())
    full = await desk.execute(SEARCH, industry="pool contractors")
    assert ":updated_at" in seen[0]
    [listing] = full.data["listings"]  # type: ignore[index,call-overload]
    assert listing["row_updated_at"] == "2024-10-09T20:05:39.000Z"
    # It is the day of the row and not a day of the license.
    assert listing["license"]["issued"] == "2019-04-02"
    _, short = await desk.short(SEARCH, industry="pool contractors")
    assert str(short.records[0].facts["updated_at"]).startswith("2024-10-09T20:05:39")
    again = await desk.execute("listings.get", id="ex-pools:P-1")
    assert again.data["listing"] == listing  # type: ignore[index,call-overload]


async def test_x7_a_table_without_that_day_is_still_read(settings: Settings) -> None:
    seen: list[str] = []

    def site(request: httpx.Request) -> httpx.Response:
        select = request.url.params["$select"]
        seen.append(select)
        if ":updated_at" in select:
            text = "Query coordinator error: query.soql.no-such-column; No such column: :updated_at"
            return httpx.Response(400, json={"message": f"{text}; position: Map(row -> 1)"})
        return table([row(1)])(request)

    desk = directories(settings, site, register())
    full = await desk.execute(SEARCH, industry="pool contractors")
    [listing] = full.data["listings"]  # type: ignore[index,call-overload]
    assert "row_updated_at" not in listing and full.provenance.failed_reads == 0
    await desk.execute("listings.get", id="ex-pools:P-1")
    assert [":updated_at" in select for select in seen] == [True, False, False]


async def test_x7_the_day_a_map_layer_was_edited_comes_with_its_rows(settings: Settings) -> None:
    desk = directories(settings, _map_layer, register(reader="arcgis", **LAYER))
    full = await desk.execute(SEARCH, industry="pool contractors")
    [listing] = full.data["listings"]  # type: ignore[index,call-overload]
    # The day the data changed, not the day somebody changed a column.
    assert listing["table_updated_at"] == "2023-07-22T04:26:40+00:00"
    assert "row_updated_at" not in listing and full.primitives[0].updated_at is None


async def test_x7_a_page_held_in_memory_keeps_the_time_it_was_read(settings: Settings) -> None:
    card = '<div class="card"><h3>Example Pools</h3><a href="/m/1">More</a></div>'
    html = f'<div class="list">{card}</div>'
    entry = register(
        reader="html_cards",
        dataset=None,
        key_column={"source": ["a@href"], "pattern": r"/m/(\d+)"},
        name_column="h3",
        columns={},
        pages={"rows": "div.card", "frame": "div.list"},
    )
    desk = directories(settings, lambda _: httpx.Response(200, html=html), entry)
    first = await desk.execute(SEARCH, industry="pool contractors")
    later = await desk.execute(SEARCH, industry="pool contractors", limit=3)
    # The second answer came from the page of the first one.
    assert first.provenance.oldest_read_at is None
    assert later.provenance.fetched_at <= first.provenance.fetched_at
    assert later.provenance.oldest_read_at


async def test_x7_published_lists_give_the_dates_and_the_site_that_the_table_has(
    settings: Settings,
) -> None:
    """The real entries over invented rows."""
    rows = {
        "data.ny.gov": {
            "facility_id": "1",
            "facility_name": "Example Children's Company",
            "street_number": "4",
            "street_name": "Example Rd",
            "additional_address": "Example North School",
            "city": "Albany",
            "state": "NY",
            "program_type": "SACC",
            "facility_status": "Registration",
            "total_capacity": "40",
        },
        "data.norfolk.gov": {
            "certification_number": "2",
            "certification_type": "Small",
            "certification_expiration_date": "2029-09-27T00:00:00.000",
            "company_name": "Example Builders",
            "city": "Norfolk",
            "state": "VA",
            "business_category": "Construction",
            "small_start_date": "2021-03-04T00:00:00.000",
        },
    }
    desk = Desk(
        settings,
        lambda http: listings.IndustryDirectoriesAdapter(settings, http),
        lambda request: table([rows[request.url.host]])(request),
    )
    child = await desk.execute("listings.get", id="ny-child-care-centers:1")
    held = child.data["listing"]  # type: ignore[index,call-overload]
    assert held["facts"]["additional_address"] == "Example North School"
    assert held["size"] == {"children": 40}
    assert "allowed, not the number enrolled" in str(child.data)
    built = await desk.execute("listings.get", id="va-norfolk-swam-certified-businesses:2")
    held = built.data["listing"]  # type: ignore[index,call-overload]
    assert held["facts"]["small_business_since"] == "2021-03-04"
    # A designation can be older than the certificate, so it is no issue date.
    assert "issued" not in held["license"]


async def test_a_row_without_a_county_is_not_counted_as_another_county(settings: Settings) -> None:
    def site(request: httpx.Request) -> httpx.Response:
        rows = [row(1, county="Larimer"), row(2), row(3, county="Boulder")]
        result = {"records": rows, "total": len(rows)}
        return httpx.Response(200, json={"success": True, "result": result})

    columns = {**register()["columns"], "county": "county"}
    entry = register(reader="ckan", sql=False, not_searchable=["county"], columns=columns)
    desk = directories(settings, site, entry)
    full = await desk.execute(SEARCH, industry="pool contractors", place="Larimer County, CO")
    [source] = full.data["directories"]  # type: ignore[index,call-overload]
    assert source["returned"] == 1
    assert source["left_out"] == {"another place": 1, "no place on the row": 1}


# What a size counts

FLEET_LISTS = {
    "us-dot-building-contractors": ("paving contractors", "EXAMPLE PAVING LLC"),
    "us-dot-specialty-and-site-services": ("demolition contractors", "EXAMPLE DEMOLITION LLC"),
    "us-dot-transport-shops-and-suppliers": ("towing companies", "EXAMPLE TOWING LLC"),
    "us-dot-home-and-vehicle-services": ("pest control companies", "EXAMPLE PEST CONTROL LLC"),
    "us-dot-materials-food-and-waste": ("concrete suppliers", "EXAMPLE CONCRETE LLC"),
}


def shipped(settings: Settings, site: Handler) -> Desk:
    """The provider with the directories that Pergamon ships."""
    return Desk(settings, lambda http: listings.IndustryDirectoriesAdapter(settings, http), site)


@pytest.mark.parametrize("directory", FLEET_LISTS)
async def test_x3_a_fleet_list_gives_power_units_and_not_trucks(
    settings: Settings, directory: str
) -> None:
    """The register counts trucks, tractors, buses, vans and limousines in one column."""
    _, name = FLEET_LISTS[directory]
    this_year = datetime.now(UTC).strftime("%d-%b-%y").upper()
    firm = {"dot_number": "9000001", "legal_name": name, "phy_state": "OH", "phy_city": "AKRON"}
    firm |= {"nbr_power_unit": "30", "driver_total": "12", "mcs150_date": this_year}
    desk = shipped(settings, table([firm]))
    for need in ("trucks", "size.trucks", "power_units"):
        asked = {"directories": [directory], "needs": [need]}
        full = await desk.execute(SEARCH, **asked)
        data = cast(dict[str, Any], full.data)
        [listing] = data["listings"]
        # The old name stays for a while, and the sentence beside it says what it counts.
        assert listing["size"] == {"power_units": 30, "trucks": 30, "drivers": 12}
        assert "size.trucks is the older name of size.power_units" in listing["size_note"]
        assert "trucks, tractors, buses, vans and limousines" in listing["size_note"]
        # The records of execute keep the old name too, and say what it counts.
        held = full.primitives[0].attributes
        assert held["size"] == listing["size"] and held["size_note"] == listing["size_note"]
        assert held["older_sizes"] == ["trucks"]
        checked = f"In {directory}, trucks was checked on size.power_units" in str(data["notes"])
        assert checked is (need != "power_units")

        _, short = await desk.short(SEARCH, **asked)
        [record] = short.records
        assert record.facts["size"] == {"power_units": 30, "drivers": 12}
        assert "size_note" not in record.facts
        assert "Power units are trucks, tractors, buses" in str(short.limitations)
        assert ("was checked on size.power_units" in str(short.limitations)) is checked
        assert record.detail
        again = await desk.gateway.execute(record.detail, request_id="again")
        assert again.data["listing"] == listing  # type: ignore[index,call-overload]


async def test_x3_a_fleet_without_a_count_is_not_shown_for_trucks(settings: Settings) -> None:
    desk = shipped(settings, table([{"dot_number": "9000002", "legal_name": "EXAMPLE PAVING LLC"}]))
    asked = {"directories": ["us-dot-building-contractors"], "needs": ["trucks"]}
    full = await desk.execute(SEARCH, **asked)
    assert full.data["listings"] == []  # type: ignore[index,call-overload]


async def test_x3_a_real_truck_count_keeps_its_name(settings: Settings) -> None:
    entry = register()
    entry["columns"] |= {"size.trucks": "trucks", "size.tractors": "tractors"}
    desk = directories(settings, table([row(1, trucks="4", tractors="9")]), entry)
    full = await desk.execute(SEARCH, directories=["ex-pools"], needs=["trucks"])
    [listing] = full.data["listings"]  # type: ignore[index,call-overload]
    assert listing["size"] == {"trucks": 4, "tractors": 9} and "size_note" not in listing
    assert "was checked on" not in str(full.data["notes"])  # type: ignore[index,call-overload]
    assert "older_sizes" not in full.primitives[0].attributes
    _, short = await desk.short(SEARCH, directories=["ex-pools"])
    assert short.records[0].facts["size"] == {"trucks": 4, "tractors": 9}


@pytest.mark.parametrize("fleet", ["read", "failed", "not_started"])
async def test_x3_a_note_on_power_units_names_only_the_lists_it_is_about(
    settings: Settings, fleet: str
) -> None:
    """One list counts trucks. The other one counts power units, and may not have been read."""
    own, mixed = register(id="ex-own"), register(id="ex-mixed", dataset="aaaa-1111")
    own["columns"] |= {"size.trucks": "trucks"}
    mixed["columns"] |= {"size.trucks": "units", "size.power_units": "units"}

    def site(request: httpx.Request) -> httpx.Response:
        if "aaaa-1111" not in str(request.url):
            return table([row(1, trucks="4"), row(3, trucks="5")])(request)
        return httpx.Response(503) if fleet == "failed" else table([row(2, units="30")])(request)

    desk = directories(settings, site, own, mixed)
    limit = 1 if fleet == "not_started" else 10
    asked = {"directories": ["ex-own", "ex-mixed"], "needs": ["trucks", "size.trucks"]}
    full = await desk.execute(SEARCH, limit=limit, **asked)
    data = cast(dict[str, Any], full.data)
    assert data["directories"][1]["status"] == fleet
    said = [note for note in data["notes"] if "was checked on" in note]
    assert len(said) == (fleet == "read")
    assert all(note.startswith("In ex-mixed, trucks was checked on size.power") for note in said)


def test_x3_no_directory_names_a_power_unit_or_currency_that_its_column_does_not() -> None:
    """A size that is read from a column of another meaning has the right name beside it."""
    for entry in shipped_entries().values():
        source = {name: column.source for name, column in entry.columns.items()}
        for old, (new, _) in listings._OLD_SIZES.items():
            shared = source.get(f"size.{old}")
            if shared and ("nbr_power_unit" in shared or "SALESVOL" in shared):
                assert source[f"size.{new}"] == shared, entry.id
        assert not (
            "nbr_power_unit" in str(source.values()) and "size.power_units" not in source
        ), entry.id


async def test_x4_revenue_without_one_unit_is_no_size(settings: Settings) -> None:
    """The column mixes units and names none, so the figure is shown as printed, with a warning."""
    list_id = "ga-atlanta-largest-employers"
    entry = shipped_entries()[list_id]
    columns = [*entry.columns.values(), *entry.key_column, entry.name_column]
    cells = dict.fromkeys((name for column in columns for name in column.source), "")
    cells |= {entry.key_column[0].source[0]: "7", entry.name_column.source[0]: "Example Mills Inc."}
    staff = entry.columns["size.employees"].source[0]
    printed = {staff: "1200", "Total_Companywide_Revenue_Volume_2024": "81.4"}
    held = cells | printed | {"Footnotes": "Example footnote"}

    def site(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/query"):
            fields = [{"name": name, "type": "esriFieldTypeString"} for name in held]
            return httpx.Response(200, json={"fields": fields})
        if request.url.params.get("returnCountOnly"):
            return httpx.Response(200, json={"count": 1})
        return httpx.Response(200, json={"features": [{"attributes": held}]})

    desk = shipped(settings, site)
    # The need works by its plain name and by the name of the time when it was a size.
    for need in ("revenue_2024", "size.revenue_2024"):
        asked = {"directories": [list_id], "needs": [need]}
        full = await desk.execute(SEARCH, **asked)
        data = cast(dict[str, Any], full.data)
        [listing] = data["listings"]
        assert listing["size"] == {"employees": 1200}
        assert listing["facts"] == {"revenue_2024": "81.4", "footnote": "Example footnote"}
        moved = f"In {list_id}, {need} was checked on facts.revenue_2024" in str(data["notes"])
        assert moved is need.startswith("size.")
        found = await desk.execute("directories.find", query=list_id, needs=[need])
        [known] = found.data["directories"]  # type: ignore[index,call-overload]
        assert known["next"]["options"]["needs"] == ["revenue_2024"]
    _, short = await desk.short(SEARCH, **asked)
    assert short.records[0].facts["facts"] == listing["facts"]
    for told in ("full time workers only", "names no unit"):
        assert told in str(short.limitations)


# Facts that another list lends


def _two_lists(settings: Settings, first: list[dict[str, Any]], second: list[dict[str, Any]]):
    """Two lists of one trade, each from its own table."""
    entries = []
    for name in ("one", "two"):
        entry = register(id=f"ex-{name}", dataset=f"{name}{name[0]}-1111", name=f"Example {name}")
        entry["columns"] |= {"phone": "phone", "address.postal_code": "postal"}
        entries.append(entry)

    def site(request: httpx.Request) -> httpx.Response:
        return table(first if "onee-1111" in str(request.url) else second)(request)

    entries[0]["dataset"], entries[1]["dataset"] = "onee-1111", "twoo-1111"
    return directories(settings, site, *entries)


SAME = {"company": "Example Pools LLC", "site": "https://www.example-pools.com"}


@pytest.mark.parametrize(
    ("bare", "branches", "lent"),
    [
        # The website names the company. Its two streets are two places.
        (
            {"phone": "(970) 555-0101"},
            [{"street": "4 Example Rd"}, {"street": "90 Sample Ave", "phone": "(970) 555-0102"}],
            {},
        ),
        (
            {"street": "4 Example Rd"},
            [{"phone": "(970) 555-0102"}, {"street": "90 Sample Ave"}],
            {},
        ),
        # Two local phones are two branches as well.
        (
            {"phone": "(970) 555-0101"},
            [{"street": "4 Example Rd"}, {"phone": "(970) 555-0102"}],
            {},
        ),
        # A number that is free to call belongs to no branch.
        (
            {"phone": "(970) 555-0101"},
            [{"street": "4 Example Rd"}, {"phone": "(800) 555-0102"}],
            {"address": "4 Example Rd"},
        ),
        # One street only, so nothing speaks against it.
        (
            {"phone": "(970) 555-0101"},
            [{"street": "4 Example Rd"}],
            {"address": "4 Example Rd"},
        ),
        # The other branch is in another city, so it is no rival here.
        (
            {"phone": "(970) 555-0101"},
            [
                {"street": "4 Example Rd"},
                {"street": "90 Sample Ave", "city": "Pueblo", "phone": "(719) 555-0102"},
            ],
            {"address": "4 Example Rd"},
        ),
        # The same street is a sign of the place itself.
        (
            {"street": "4 Example Rd", "postal": "80537"},
            [
                {"street": "4 Example Road", "postal": "80537", "phone": "(970) 555-0101"},
                {"street": "90 Sample Ave", "phone": "(970) 555-0102"},
            ],
            {"phone": "+19705550101"},
        ),
    ],
)
async def test_x2_a_shared_website_lends_no_street_or_phone_of_another_branch(
    settings: Settings, bare: dict[str, str], branches: list[dict[str, str]], lent: dict[str, str]
) -> None:
    desk = _two_lists(
        settings,
        [row(1, **SAME, **bare)],
        [row(n, **SAME | branch) for n, branch in enumerate(branches, 2)],
    )
    full = await desk.execute(SEARCH, directories=["ex-one", "ex-two"])
    listed = {item["id"]: item for item in full.data["listings"]}  # type: ignore[index,call-overload]
    added = listed["ex-one:P-1"].get("from_other_lists", {})
    values = {name: shown["value"] for name, shown in added.items()}
    assert {n: v["street"] if n == "address" else v for n, v in values.items()} == lent
    # The rows still point at each other.
    assert "ex-two:P-2" in listed["ex-one:P-1"]["possible_matches"]


async def test_x2_an_office_phone_of_two_branches_lends_the_website_only(
    settings: Settings,
) -> None:
    shared = {"company": "Example Pools LLC", "phone": "(970) 555-0101"}
    desk = _two_lists(
        settings,
        [row(1, **shared), row(2, **shared, street="90 Sample Ave")],
        [row(3, **shared, street="4 Example Rd", site="https://www.example-pools.com")],
    )
    full = await desk.execute(SEARCH, directories=["ex-one", "ex-two"])
    listed = {item["id"]: item for item in full.data["listings"]}  # type: ignore[index,call-overload]
    assert [*listed["ex-one:P-1"]["from_other_lists"]] == ["website"]
