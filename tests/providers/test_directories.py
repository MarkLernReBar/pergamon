from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from conftest import call_adapter
from fastapi.testclient import TestClient

from pergamon.app import create_app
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
    record_none, _, _ = _parse_bbb_profile(base_html, url)
    assert record_none["website"] is None

    # Adding the real BBB "Visit Website" anchor extracts the business website.
    with_anchor = base_html.replace(
        "</body>",
        '<a href="https://www.ryzesuperfoods.com/" rel="nofollow noreferrer"'
        ' target="_blank">Visit Website</a></body>',
    )
    record_anchor, _, _ = _parse_bbb_profile(with_anchor, url)
    assert record_anchor["website"] == "https://www.ryzesuperfoods.com/"

    # External JSON-LD url fallback works when no Visit Website anchor is present.
    with_jsonld_url = base_html.replace(
        f'"url":"{url}"',
        '"url":"https://ryzesuperfoods.example/"',
    )
    record_jsonld, _, _ = _parse_bbb_profile(with_jsonld_url, url)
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
    with pytest.raises(UpstreamError, match="not evidence"):
        await YellowPagesAdapter(http).execute(
            "businesses.search", YellowPagesSearchOptions(query="coffee"), request_id="test"
        )
    with pytest.raises(UpstreamError, match="not evidence"):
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


async def _search(settings, adapter, options, page: str):
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page)),
        resolve_dns=False,
    )
    try:
        return await adapter(http).execute("businesses.search", options, request_id="test")
    finally:
        await http.close()


SEARCHES = [
    (YellowPagesAdapter, YellowPagesSearchOptions(query="coffee"), "/austin-tx/mip/example-1"),
    (BBBAdapter, BBBSearchOptions(query="coffee"), "/us/tx/austin/profile/cafe/example-1"),
]


@pytest.mark.parametrize(("adapter", "options", "link"), SEARCHES)
@pytest.mark.parametrize(
    "page",
    [
        "",
        "<html><body><h1>Please accept cookies to continue</h1></body></html>",
        "<html><body><p>1,000 results</p><div class='new-card'>Example Cafe</div></body></html>",
        # A script that knows the words is not the page saying them.
        "<html><body><script>var none = 'No results found';</script></body></html>",
        # Listings are there under a new layout, so the words belong to something else.
        "<html><body><p>No results found</p><a href='{link}'>Example Cafe</a></body></html>",
        "<html><body><div class='result result-card'><b>Example Cafe</b></div></body></html>",
        "<html><body><p>Can't find a business near you?</p></body></html>",
    ],
)
async def test_an_unreadable_search_page_is_not_an_empty_result(
    settings, adapter, options, link, page
) -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await _search(settings, adapter, options, page.replace("{link}", link))


@pytest.mark.parametrize(("adapter", "options", "link"), SEARCHES)
@pytest.mark.parametrize(
    "words",
    [
        "No results found for <b>coffee</b>",
        "0 results",
        "We couldn't find any businesses near you",
        "Your search did not return any matching results.",
        "Sorry, we couldn't find results for coffee",
        "Showing: 0 results for coffee",
    ],
)
async def test_a_stated_empty_search_stays_empty(settings, adapter, options, link, words) -> None:
    result = await _search(settings, adapter, options, f"<html><body><p>{words}</p></body></html>")
    assert result.data["businesses"] == [] and result.data["count"] == 0
    assert result.primitives == []


@pytest.mark.parametrize(("adapter", "options", "link"), SEARCHES)
async def test_skipped_listings_are_counted(settings, adapter, options, link) -> None:
    good = (
        f"<div class='result result-card'><h3 class='result-business-name'>"
        f"<a class='business-name' href='{link}'>Example Cafe</a></h3></div>"
    )
    result = await _search(
        settings, adapter, options, good + "<div class='result result-card'>?</div>"
    )
    assert result.data["count"] == 1
    assert result.data["note"].startswith("1 listings")
    assert "note" not in (await _search(settings, adapter, options, good)).data


@pytest.mark.parametrize(
    "page",
    [
        "<html><body><h1>Access denied</h1></body></html>",
        '<script type="application/ld+json">{"@type": "LocalBusiness"}</script>',
    ],
)
async def test_a_foreign_page_is_not_a_yellow_pages_profile(settings, page) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page)),
        resolve_dns=False,
    )
    with pytest.raises(UpstreamError, match="Yellow Pages profile"):
        await YellowPagesAdapter(http).execute(
            "profiles.get",
            YellowPagesProfileOptions(url="https://www.yellowpages.com/austin-tx/mip/example-1"),
            request_id="test",
        )
    await http.close()


@pytest.mark.parametrize(
    ("employee", "names", "skipped"),
    [
        (None, [], False),
        ([], [], False),
        ({"name": "Ada Park"}, ["Ada Park"], False),
        ([{"name": "Ada Park"}, {"label": "Lee"}], ["Ada Park"], True),
    ],
)
async def test_bbb_people_that_cannot_be_read_are_counted(
    settings, employee, names, skipped
) -> None:
    business = {"@type": "LocalBusiness", "name": "Example Cafe"}
    if employee is not None:
        business["employee"] = employee
    page = f'<script type="application/ld+json">{json.dumps(business)}</script>'
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page)),
        resolve_dns=False,
    )
    result = await BBBAdapter(http).execute(
        "profiles.get",
        BBBProfileOptions(url="https://www.bbb.org/us/tx/austin/profile/cafe/example-1"),
        request_id="test",
    )
    await http.close()
    assert [person["name"] for person in result.data["contacts"]] == names
    assert ("note" in result.data) is skipped


def _yp_card(number: int, website: str | None) -> str:
    link = f'<a class="track-visit-website" href="{website}">Website</a>' if website else ""
    return (
        f'<div class="result"><a class="business-name" href="/austin-tx/mip/example-{number}">'
        f'Example {number}</a><div class="phones">(512) 555-01{number:02}</div>{link}</div>'
    )


async def test_a_page_that_yellow_pages_made_is_not_the_website(settings) -> None:
    own = "http://www.examplefloors.com"
    made = "http://examplefloorco.localsearch.com"
    # The directory also links to the listing of another business.
    other = "http://yellowpages.com/austin-tx/mip/sample-tile-22"
    lookalike = "https://notyellowpages.com/austin"
    cards = [_yp_card(n, site) for n, site in enumerate((own, made, other, None, lookalike), 1)]
    business = {"@type": "LocalBusiness", "name": "Example 2", "url": made}
    profile = (
        f'<script type="application/ld+json">{json.dumps(business)}</script>'
        f'<a class="track-visit-website" href="{made}">Website</a>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        page = "".join(cards) if request.url.path == "/search" else profile
        return httpx.Response(200, text=page)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = YellowPagesAdapter(http)
    listed = await adapter.execute(
        "businesses.search", YellowPagesSearchOptions(query="floors"), request_id="test"
    )
    read = await adapter.execute(
        "profiles.get",
        YellowPagesProfileOptions(url="https://www.yellowpages.com/austin-tx/mip/example-2"),
        request_id="test",
    )
    await http.close()
    rows = listed.data["businesses"]
    assert [row["website"] for row in rows] == [own, None, None, None, lookalike]
    assert [row["directory_page"] for row in rows] == [None, made, other, None, None]
    assert listed.data["website_note"].startswith("2 of 5 listings have no website here")
    assert [card.website for card in listed.primitives] == [own, None, None, None, lookalike]
    assert read.data["business"]["website"] is None
    assert read.data["business"]["directory_page"] == made
    assert "Yellow Pages made itself" in read.data["business"]["website_note"]
    assert read.primitives[0].website is None


@pytest.mark.parametrize(
    ("adapter", "options", "imitates"),
    [
        (YellowPagesAdapter, YellowPagesSearchOptions(query="floors"), False),
        (BBBAdapter, BBBSearchOptions(query="floors"), True),
    ],
)
async def test_yellow_pages_is_asked_with_an_ordinary_request(
    settings, monkeypatch, adapter, options, imitates
) -> None:
    asked: list[bool] = []

    async def get(url: str, **given: object) -> None:
        asked.append(bool(given.get("browser")))
        raise UpstreamError("stop here")

    http = HttpGateway(settings, resolve_dns=False)
    monkeypatch.setattr(http, "get", get)
    with pytest.raises(UpstreamError, match="stop here"):
        await adapter(http).execute("businesses.search", options, request_id="test")
    await http.close()
    assert asked == [imitates]


_FIRST = "http://www.example.com"
_INSIDE = ("/austin-tx/mip/example-2", "#", "javascript:void(0)", "mailto:office@example.com")


@pytest.mark.parametrize(
    ("printed", "website", "note"),
    [
        (f"{_FIRST} http://www.example.net", _FIRST, "More is printed"),
        ("www.example.com (new site)", "https://www.example.com", "More is printed"),
        ("http://ask at the desk", None, "A website is printed"),
        ("//www.example.com", "https://www.example.com", None),
        (_FIRST, _FIRST, None),
        *((link, None, None) for link in _INSIDE),
        ("http://", None, None),
    ],
)
def test_every_part_of_a_printed_website_is_kept(
    settings, printed: str, website: str | None, note: str | None
) -> None:
    """X7. A business that prints a website must not look like one without a website."""
    link = f'<a class="track-visit-website" href="{printed}">Website</a>'
    business = {"@type": "LocalBusiness", "name": "Example 1", "url": printed}
    data = f'<script type="application/ld+json">{json.dumps(business)}</script>'

    def handler(request: httpx.Request) -> httpx.Response:
        page = _yp_card(1, printed) + _yp_card(2, None) if request.url.path == "/search" else data
        return httpx.Response(200, text=page + (link if request.url.path != "/search" else ""))

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    text = printed if note else None
    calls = [
        ("yellowpages", "https://www.yellowpages.com/austin-tx/mip/example-1"),
        ("bbb", "https://www.bbb.org/us/tx/austin/profile/floors/example-1-0825-1000"),
    ]
    with TestClient(app) as client:
        search = {"provider": "yellowpages", "capability": "businesses.search"}
        listed = client.post("/v1/scrape", json=search | {"options": {"query": "floors"}}).json()
        row, empty = listed["data"]["businesses"]
        assert (row["website"], row["website_text"]) == (website, text)
        assert empty["website"] is None and empty["website_text"] is None
        assert (f"1 of 2 listings: {note}" in listed["data"].get("note", "")) is bool(note)
        for provider, url in calls:
            call = {"provider": provider, "capability": "profiles.get", "options": {"url": url}}
            record = client.post("/v1/scrape", json=call).json()["data"]["business"]
            assert (record["website"], record["website_text"]) == (website, text)
            assert (record["website_note"] or "").startswith(note or "")
            short = client.post("/v1/records", json={"calls": [call]}).json()["sources"]
            shown = json.dumps(short)
            for value in filter(None, (website, text, record["website_note"])):
                assert json.dumps(value) in shown


async def test_the_page_of_a_directory_is_the_site_of_the_company_that_runs_it(settings) -> None:
    """Yelp itself has the front page of Yelp as its website. A shop has a page there."""
    link = '<a class="track-visit-website" href="{0}">Website</a><a href="{0}">Visit Website</a>'
    for name, address, field in (
        ("Yelp Inc", "https://www.yelp.com/", "website"),
        ("Example Floors", "https://www.yelp.com/biz/example-floors", "web_page"),
    ):
        data = json.dumps({"@type": "LocalBusiness", "name": name})
        page = f'<script type="application/ld+json">{data}</script>{link.format(address)}'
        answer = httpx.MockTransport(lambda _, page=page: httpx.Response(200, text=page))
        http = HttpGateway(settings, transport=answer, resolve_dns=False)
        for adapter, url in (
            (YellowPagesAdapter, "https://www.yellowpages.com/austin-tx/mip/example-1"),
            (BBBAdapter, "https://www.bbb.org/us/tx/austin/profile/floors/example-1-0825-1000"),
        ):
            read = await call_adapter(adapter(http), "profiles.get", {"url": url})
            site = {key: read.data["business"][key] for key in ("website", "web_page")}
            assert site == {"website": None, "web_page": None} | {field: address}
        await http.close()


@pytest.mark.parametrize("status", [403, 429, 503])
async def test_a_page_read_after_a_challenge_is_whole(settings, monkeypatch, status: int) -> None:
    """The homepage solves the challenge. If it does not, the answer is an error."""
    business = json.dumps({"@type": "LocalBusiness", "name": "Example Cafe"})
    page = f'<script type="application/ld+json">{business}</script>'
    warm = False
    solves = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal warm
        warm = warm or (solves and request.url.path == "/")
        if warm:
            return httpx.Response(200, text=page)
        return httpx.Response(status, text="Just a moment", headers={"cf-mitigated": "challenge"})

    async def at_once(delay: float) -> None:
        return None

    monkeypatch.setattr("pergamon.http.asyncio.sleep", at_once)
    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    url = "https://www.bbb.org/us/tx/austin/profile/cafe/example-1"
    call = {"provider": "bbb", "capability": "profiles.get", "options": {"url": url}}
    with TestClient(app) as client:
        answer = client.post("/v1/scrape", json=call).json()
        assert answer["data"]["business"]["name"] == "Example Cafe"
        assert (answer["partial"], answer["provenance"]["failed_reads"]) == (False, 0)
        warm = solves = False
        assert client.post("/v1/scrape", json=call | {"cache_ttl_seconds": 0}).status_code >= 400
