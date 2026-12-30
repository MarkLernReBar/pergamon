from __future__ import annotations

from pathlib import Path

import httpx
import pytest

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
    with pytest.raises(UpstreamError, match="search layout changed"):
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


    def changed_search(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>Unexpected shell page</body></html>")

    http = HttpGateway(settings, transport=httpx.MockTransport(changed_search), resolve_dns=False)
    adapter = AllBizAdapter(http)
    with pytest.raises(UpstreamError, match="search layout changed"):
        await adapter.execute(
            "businesses.search", AllBizSearchOptions(query="Stripe"), request_id="test"
        )
    await http.close()

    def empty_search(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><body><div class='x__countBand'>No results found</div></body></html>",
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(empty_search), resolve_dns=False)
    adapter = AllBizAdapter(http)
    empty = await adapter.execute(
        "businesses.search", AllBizSearchOptions(query="NoSuchCompanyZzz"), request_id="test"
    )
    assert empty.data["count"] == 0 and empty.primitives == []
    await http.close()


def test_allbiz_rejects_arbitrary_profile_urls() -> None:
    with pytest.raises(ValueError):
        AllBizProfileOptions(url="https://example.com/business/foo")
    with pytest.raises(ValueError):
        AllBizProfileOptions(url="https://www.allbiz.com/business/foo?foo=bar")
