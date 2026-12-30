from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.directories import (
    BBBAdapter,
    BBBProfileOptions,
    BBBSearchOptions,
    YellowPagesAdapter,
    YellowPagesProfileOptions,
    YellowPagesSearchOptions,
    _parse_bbb_profile,
)

FIXTURES = Path(__file__).resolve().parent


async def test_yellowpages_search_and_profile_fields(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.yellowpages.com"
        if request.url.path == "/search":
            assert request.url.params["search_terms"] == "coffee"
            assert request.url.params["geo_location_terms"] == "Austin, TX"
            return httpx.Response(200, text=(FIXTURES / "yellowpages_search.html").read_text())
        assert request.url.path == (
            "/austin-tx/mip/summer-moon-coffee-south-1st-9992223"
        )
        return httpx.Response(200, text=(FIXTURES / "yellowpages_profile.html").read_text())

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = YellowPagesAdapter(http)
    listed = await adapter.execute(
        "businesses.search",
        YellowPagesSearchOptions(query="coffee", location="Austin, TX", limit=1),
        request_id="test",
    )
    assert listed.data["count"] == 1
    card = listed.primitives[0]
    assert card.kind == "organization"
    assert card.title == "Summer Moon Coffee (South 1st)"
    assert card.headquarters == "3115 S 1st St # 1B, Austin, TX 78704"
    assert card.attributes["phone"] == "(512) 804-1665"
    assert card.attributes["categories"] == [
        "Coffee & Espresso Restaurants",
        "Coffee Shops",
        "Restaurants",
    ]
    assert card.attributes["reviews"] == 1
    profile = await adapter.execute(
        "profiles.get",
        YellowPagesProfileOptions(url=str(card.url)),
        request_id="test",
    )
    await http.close()
    company = profile.primitives[0]
    assert company.kind == "organization"
    assert company.attributes["phone"] == "(512) 804-1665"
    assert company.attributes["emails"] == ["south@summermooncoffee.com"]
    assert company.attributes["website"] == (
        "https://locations.summermooncoffee.com/locations/south-first-austin"
    )
    assert company.attributes["categories"] == [
        "Coffee Shops",
        "Coffee & Espresso Restaurants",
        "Restaurants",
    ]
    assert company.attributes["rating"] == 5.0
    assert company.attributes["review_count"] == 1
    assert company.attributes["years_in_business"] == "24 Years in Business"


async def test_bbb_search_and_profile_include_principal_and_rating(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.bbb.org"
        if request.url.path == "/search":
            assert request.url.params["find_text"] == "coffee"
            assert request.url.params["find_loc"] == "Austin, TX"
            return httpx.Response(200, text=(FIXTURES / "bbb_search.html").read_text())
        assert request.url.path == (
            "/us/tx/austin/profile/coffee-and-tea/ryze-inc-0825-1000235729"
        )
        return httpx.Response(200, text=(FIXTURES / "bbb_profile.html").read_text())

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = BBBAdapter(http)
    listed = await adapter.execute(
        "businesses.search",
        BBBSearchOptions(query="coffee", location="Austin, TX", limit=1),
        request_id="test",
    )
    assert listed.data["count"] == 1
    card = listed.primitives[0]
    assert card.kind == "organization"
    assert card.title == "Ryze, Inc."
    assert card.headquarters == "600 Congress Ave Fl 14, Austin, TX 78701-3263"
    assert card.attributes["rating"] == "A+"
    assert card.attributes["accredited"] is True
    assert card.attributes["phone"] == "(617) 221-3852"

    profile = await adapter.execute(
        "profiles.get",
        BBBProfileOptions(url=str(card.url)),
        request_id="test",
    )
    await http.close()
    company, founder = profile.primitives
    assert company.kind == "organization"
    assert company.attributes["rating"] == "A+"
    assert company.attributes["founding_date"] == "2020-05-01"
    assert company.attributes["accredited"] is True
    assert company.attributes["latitude"] == 30.26809
    assert company.attributes["complaints_last_3_years"] == "894"
    assert founder.kind == "person"
    assert founder.title == "Ms. Andrée Werner"
    assert founder.roles == ["Co-Founder"]
    assert founder.affiliations == ["Ryze, Inc."]


async def test_directory_challenge_fails_honestly(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.yellowpages.com"
        return httpx.Response(
            403,
            text="<html><head><title>Just a moment...</title></head></html>",
            headers={"cf-mitigated": "challenge"},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(UpstreamRejected, match="Cloudflare challenge"):
        await YellowPagesAdapter(http).execute(
            "businesses.search", YellowPagesSearchOptions(query="coffee"), request_id="test"
        )
    await http.close()


def test_directory_profile_urls_reject_other_hosts() -> None:
    with pytest.raises(ValueError):
        YellowPagesProfileOptions(url="https://example.com/austin-tx/mip/example")
    with pytest.raises(ValueError):
        BBBProfileOptions(url="https://example.com/us/tx/austin/profile/coffee/foo")


def test_bbb_profile_extracts_visit_website_and_json_ld_fallback() -> None:
    url = "https://www.bbb.org/us/tx/austin/profile/coffee-and-tea/ryze-inc-0825-1000235729"
    base_html = (FIXTURES / "bbb_profile.html").read_text()
    # Base fixture has only bbb.org url and social sameAs links -> website stays None.
    record_none, _ = _parse_bbb_profile(base_html, url)
    assert record_none["website"] is None

    # Adding the real BBB "Visit Website" anchor extracts the business website.
    with_anchor = base_html.replace(
        "</body>",
        '<a href="https://www.ryzesuperfoods.com/" rel="nofollow noreferrer"'
        ' target="_blank">Visit Website</a></body>',
    )
    record_anchor, _ = _parse_bbb_profile(with_anchor, url)
    assert record_anchor["website"] == "https://www.ryzesuperfoods.com/"

    # External JSON-LD url fallback works when no Visit Website anchor is present.
    with_jsonld_url = base_html.replace(
        f'"url":"{url}"',
        '"url":"https://ryzesuperfoods.example/"',
    )
    record_jsonld, _ = _parse_bbb_profile(with_jsonld_url, url)
    assert record_jsonld["website"] == "https://ryzesuperfoods.example/"


async def test_directory_pagination_params(settings) -> None:
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, dict(request.url.params)))
        if request.url.host == "www.yellowpages.com":
            return httpx.Response(200, text=(FIXTURES / "yellowpages_search.html").read_text())
        return httpx.Response(200, text=(FIXTURES / "bbb_search.html").read_text())

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    yp = await YellowPagesAdapter(http).execute(
        "businesses.search",
        YellowPagesSearchOptions(query="coffee", location="Austin, TX", limit=1, page=2),
        request_id="test",
    )
    bbb = await BBBAdapter(http).execute(
        "businesses.search",
        BBBSearchOptions(query="coffee", location="Austin, TX", limit=1, page=3),
        request_id="test",
    )
    await http.close()
    assert yp.data["page"] == 2
    assert bbb.data["page"] == 3
    assert seen[0][1]["page"] == "2"
    assert seen[1][1]["page"] == "3"


async def test_directory_search_fails_honestly_on_changed_layout_and_challenge(
    settings,
) -> None:
    def changed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body>Redesigned shell with no cards</body></html>")

    http = HttpGateway(settings, transport=httpx.MockTransport(changed), resolve_dns=False)
    with pytest.raises(UpstreamError, match="search layout changed"):
        await YellowPagesAdapter(http).execute(
            "businesses.search", YellowPagesSearchOptions(query="coffee"), request_id="test"
        )
    with pytest.raises(UpstreamError, match="search layout changed"):
        await BBBAdapter(http).execute(
            "businesses.search", BBBSearchOptions(query="coffee"), request_id="test"
        )
    await http.close()

    def soft_challenge(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><head><title>Just a moment...</title></head><body>cf-chl</body></html>",
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(soft_challenge), resolve_dns=False)
    with pytest.raises(UpstreamRejected, match="Cloudflare challenge"):
        await BBBAdapter(http).execute(
            "businesses.search", BBBSearchOptions(query="coffee"), request_id="test"
        )
    await http.close()

    def genuine_empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><body><div class='no-results'>No results found</div></body></html>",
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(genuine_empty), resolve_dns=False)
    yp_empty = await YellowPagesAdapter(http).execute(
        "businesses.search", YellowPagesSearchOptions(query="zzzznotreal"), request_id="test"
    )
    bbb_empty = await BBBAdapter(http).execute(
        "businesses.search", BBBSearchOptions(query="zzzznotreal"), request_id="test"
    )
    assert yp_empty.data["count"] == 0 and bbb_empty.data["count"] == 0
    await http.close()
