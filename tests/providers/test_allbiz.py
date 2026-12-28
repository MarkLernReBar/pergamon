from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.allbiz import (
    AllBizAdapter,
    AllBizProfileOptions,
    AllBizSearchOptions,
)

FIXTURES = Path(__file__).resolve().parent


async def test_allbiz_search_and_profile_extract_public_directory_data(settings) -> None:
    search_html = (FIXTURES / "allbiz_search.html").read_text()
    profile_html = (FIXTURES / "allbiz_profile.html").read_text()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.host == "www.allbiz.com"
        if request.url.path == "/search":
            assert request.url.params["ss"] == "Magnetic Ticket"
            assert request.url.params["searchcity"] == "Dallas, TX"
            return httpx.Response(200, text=search_html)
        assert request.url.path == (
            "/business/magnetic-ticket-label-corporation_1i-214-634-8600"
        )
        return httpx.Response(200, text=profile_html)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = AllBizAdapter(http)
    listed = await adapter.execute(
        "businesses.search",
        AllBizSearchOptions(query="Magnetic Ticket", location="Dallas, TX", limit=1),
        request_id="test",
    )
    assert listed.data["count"] == 1 and listed.data["total"] == 1
    assert listed.page and listed.page.total == 1
    row = listed.primitives[0]
    assert row.kind == "organization" and row.title == "Magnetic Ticket & Label Corporation"
    assert row.identifiers == {
        "allbiz_slug": "magnetic-ticket-label-corporation_1i-214-634-8600"
    }
    assert row.headquarters == "8719 Diplomacy Row, Dallas, TX 75247"
    assert row.website == "magticket.com"
    assert row.attributes["phone"] == "+1 214-634-8600"
    assert row.attributes["rating"] == 4.0
    assert row.attributes["reviews"] == 13
    assert row.attributes["distance"] == "8.5 km"
    assert "Facebook" in row.attributes["social_links"]

    profile = await adapter.execute(
        "profiles.get",
        AllBizProfileOptions(url=str(row.url)),
        request_id="test",
    )
    await http.close()
    company = profile.primitives[0]
    assert company.kind == "organization"
    assert company.attributes["phone"] == "(214) 634-8600"
    assert company.attributes["emails"] == [
        "sales@magticket.com",
        "webmaster@magticket.com",
        "admin@magticket.com",
        "ticketsaleseu@magticket.com",
        "ticketsales@magticket.com",
    ]
    assert company.attributes["annual_sales_range"] == "$25,000,000 - 74,990,000"
    assert company.attributes["employee_range"] == "100-250"
    assert company.attributes["website"] == "http://www.magticket.com"
    assert len(profile.primitives) == 10
    contact = profile.primitives[1]
    assert contact.kind == "person" and contact.title == "Peter A. Pyhrr"
    assert contact.roles == ["CEO"] and contact.affiliations == [
        "Magnetic Ticket & Label Corporation"
    ]
    assert contact.attributes["emails"] == ["ppyhrr@magticket.com"]
    assert len(seen) == 2


async def test_allbiz_fails_honestly_on_challenge_and_changed_layout(settings) -> None:
    def challenged(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.allbiz.com"
        return httpx.Response(
            403,
            text="<html><head><title>Just a moment...</title></head></html>",
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(challenged), resolve_dns=False)
    adapter = AllBizAdapter(http)
    with pytest.raises(UpstreamRejected, match="Cloudflare challenge"):
        await adapter.execute(
            "businesses.search", AllBizSearchOptions(query="Stripe"), request_id="test"
        )
    await http.close()

    def changed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>No structured profile here</body></html>")

    http = HttpGateway(settings, transport=httpx.MockTransport(changed), resolve_dns=False)
    adapter = AllBizAdapter(http)
    with pytest.raises(UpstreamError, match="layout changed"):
        await adapter.execute(
            "profiles.get",
            AllBizProfileOptions(
                url="https://www.allbiz.com/business/magnetic-ticket-label-corporation_1i-214-634-8600"
            ),
            request_id="test",
        )
    await http.close()

    def changed_search(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>Unexpected shell page</body></html>")

    http = HttpGateway(settings, transport=httpx.MockTransport(changed_search), resolve_dns=False)
    adapter = AllBizAdapter(http)
    with pytest.raises(UpstreamError, match="not evidence"):
        await adapter.execute(
            "businesses.search", AllBizSearchOptions(query="Stripe"), request_id="test"
        )
    await http.close()

    def empty_search(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<html><body><div class='x__countBand'>No results found</div></body></html>"
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(empty_search), resolve_dns=False)
    adapter = AllBizAdapter(http)
    empty = await adapter.execute(
        "businesses.search", AllBizSearchOptions(query="NoSuchCompanyZzz"), request_id="test"
    )
    assert empty.data["count"] == 0 and empty.primitives == []
    await http.close()


async def test_allbiz_search_pagination_sends_p_param(settings) -> None:
    search_html = (FIXTURES / "allbiz_search.html").read_text()
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        return httpx.Response(200, text=search_html)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = AllBizAdapter(http)
    p2 = await adapter.execute(
        "businesses.search",
        AllBizSearchOptions(query="Magnetic Ticket", location="Dallas, TX", limit=1, page=2),
        request_id="test",
    )
    await http.close()
    assert p2.data["page"] == 2
    assert seen_params[0]["p"] == "2"


def test_allbiz_rejects_arbitrary_profile_urls() -> None:
    with pytest.raises(ValueError):
        AllBizProfileOptions(url="https://example.com/business/foo")
    with pytest.raises(ValueError):
        AllBizProfileOptions(url="https://www.allbiz.com/business/foo?foo=bar")


async def _read(settings, capability, options, page: str):
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page)),
        resolve_dns=False,
    )
    try:
        return await AllBizAdapter(http).execute(capability, options, request_id="test")
    finally:
        await http.close()


SEARCH = ("businesses.search", AllBizSearchOptions(query="Example Cafe"))
BAND = '<div class="search-module__x__countBand">{}</div>'
ROW = '<li class="search-module__x__resultRow">{}</li>'
NAME = (
    '<a class="search-module__x__bizName" '
    'href="https://www.allbiz.com/business/example-cafe_1">Example Cafe</a>'
)


@pytest.mark.parametrize(
    "page",
    [
        "<html><body>Sign in to continue</body></html>",
        BAND.format("12 Results") + "<section>Example Cafe</section>",
        BAND.format("12 Results") + ROW.format("Example Cafe"),
        "<p>No results found</p>" + NAME,
    ],
)
async def test_an_unreadable_search_page_is_not_an_empty_result(settings, page) -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await _read(settings, *SEARCH, page)


@pytest.mark.parametrize(
    "page",
    [BAND.format("No results"), BAND.format("0 Results"), "<p>No results found for Example</p>"],
)
async def test_a_stated_empty_search_stays_empty(settings, page) -> None:
    result = await _read(settings, *SEARCH, page)
    assert result.data["businesses"] == [] and not result.data["total"]


async def test_skipped_listings_are_counted(settings) -> None:
    page = BAND.format("2 Results") + ROW.format(NAME) + ROW.format("Example")
    result = await _read(settings, *SEARCH, page)
    assert result.data["count"] == 1 and result.data["note"].startswith("1 listings")


@pytest.mark.parametrize(
    ("contacts", "note"),
    [
        ({"contacts": []}, None),
        ({"contacts": None}, None),
        ({}, "not evidence"),
        ({"contacts": "$L12"}, "not evidence"),
        ({"contacts": [{"label": "Lee"}]}, "1 listed contacts"),
    ],
)
async def test_a_contact_list_that_cannot_be_read_is_not_empty(settings, contacts, note) -> None:
    text = json.dumps(
        {"business": {"name": "Example Cafe", "urlAllBiz": "example-cafe_1", **contacts}},
        separators=(",", ":"),
    )
    result = await _read(
        settings,
        "profiles.get",
        AllBizProfileOptions(url="https://www.allbiz.com/business/example-cafe_1"),
        f"<script>self.__next_f.push([1,{json.dumps(text)}])</script>",
    )
    assert result.data["contacts"] == []
    assert note in result.data["note"] if note else "note" not in result.data


_FIRST, _NEW = "http://www.example.com", "www.example.com"


@pytest.mark.parametrize(
    ("printed", "website", "note"),
    [
        (f"{_FIRST} http://www.example.net", _FIRST, "More is printed"),
        (f"{_NEW};www.example.net", _NEW, "More is printed"),
        (f"{_NEW} (new site)", _NEW, "More is printed"),
        (f"#1 plumber {_NEW}", _NEW, "More is printed"),
        ("office@example.com", None, "A website is printed"),
        ("ask at the desk", None, "A website is printed"),
        (f"//{_NEW}", _NEW, None),
        (_NEW, _NEW, None),
        ("N/A", None, None),
        ("-", None, None),
    ],
)
def test_every_part_of_a_printed_website_is_kept(
    settings, printed: str, website: str | None, note: str | None
) -> None:
    """X7. A business that prints a website must not look like one without a website."""
    pages = {
        "/search": (FIXTURES / "allbiz_search.html").read_text(),
        "": (FIXTURES / "allbiz_profile.html").read_text(),
    }
    pages["/search"] = pages["/search"].replace(">magticket.com<", f">{printed}<")
    pages[""], changed = re.subn(
        r'(\\"website\\":\\")[^"\\]*', lambda found: found[1] + printed, pages[""]
    )
    assert changed and printed in pages["/search"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=pages.get(request.url.path, pages[""]))

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    with TestClient(app) as client:
        search = {"provider": "allbiz", "capability": "businesses.search"}
        listed = client.post("/v1/scrape", json=search | {"options": {"query": "tickets"}}).json()
        row = listed["data"]["businesses"][0]
        page = {"url": f"https://www.allbiz.com/business/{row['slug']}"}
        call = {"provider": "allbiz", "capability": "profiles.get", "options": page}
        record = client.post("/v1/scrape", json=call).json()["data"]["business"]
        short = client.post("/v1/records", json={"calls": [call]}).json()["sources"]
    text = printed if note else None
    for each in (row, record):
        assert (each["website"], each["website_text"]) == (website, text)
    assert (f"listings: {note}" in listed["data"].get("note", "")) is bool(note)
    assert (record["website_note"] or "").startswith(note or "")
    shown = json.dumps(short)
    for value in filter(None, (website, text, record["website_note"])):
        assert json.dumps(value) in shown
