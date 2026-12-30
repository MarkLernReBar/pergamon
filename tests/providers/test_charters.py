from __future__ import annotations

import json
import os

import httpx
import pytest
from conftest import call_adapter
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.charters import (
    ND_ROSTER_URL,
    WA_ROSTER_URL,
    StateChartersAdapter,
    StateCharterSearchOptions,
    build_adapters,
)


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def adapter(settings, handler) -> StateChartersAdapter:
    return StateChartersAdapter(gateway(settings, handler))


WA_PAGE = """<!DOCTYPE html>
<html><head><title>List of Washington State Chartered Banks</title></head><body>
<div class="clearfix text-formatted field field--name-body field__item">
<p><strong>Locating Bank Branches:</strong> This list does not include locations for
individual bank branches doing business in Washington.</p>
<p><strong>Example Bank</strong><br>1 Main Street<br>Seattle, WA 98101<br>
President &amp; CEO: Person Name<br>(206) 555-0100<br>
<a href="http://www.examplebank.com/">www.examplebank.com</a></p>
<p><strong>1<sup>st</sup> Charter Bank</strong><br>9 Other Road<br>Olympia, Washington 98501<br>
CEO: Another Name<br><a href="mailto:hello@charter.example">hello@charter.example</a></p>
<p><strong>Script Bank</strong><br>3 Third Street<br>Tacoma, WA 98402<br>
<a href="javascript:void(0)">website</a></p>
</div>
<div class="clearfix text-formatted field field--name-body field__item">
<p><strong>Footer heading</strong></p></div>
</body></html>"""


def nd_page(*entries: tuple[str, str, str, str], pager: str = "") -> str:
    groups = []
    for name, street, city_state, website in entries:
        groups.append(
            f"""<div class="view-grouping">
  <div class="view-grouping-header"><h2>{name}</h2></div>
  <div class="view-grouping-content">
    <div class="view-grouping">
      <div class="view-grouping-header"><div class="container"><div class="row">
        <div class="col-md-3"><strong>Address:</strong><br> {street}<br> {city_state}</div>
        <div class="col-md-9"><strong>Contact Information:</strong><br>
        Primary Phone: 7015550100 <br> Website:
        <a href="{website}">{website}</a></div>
      </div></div></div>
    </div>
  </div>
  <div class="view-grouping-content"><h3>Branches</h3>
    <div class="view-grouping">
      <div class="view-grouping-header"><strong>Address:</strong><br>1 Branch Way<br>
      Gilbert, AZ 85233</div>
    </div>
  </div>
</div>"""
        )
    return f"""<div class="institute-search view">
<form class="views-exposed-form" action="/dfi/about-dfi/banks/banks-search" method="get">
<input type="text" id="edit-title" name="title" value="" />
</form>
<div class="view-content">{"".join(groups)}</div>
{pager}
</div>"""


ND_PAGER = (
    '<nav class="pager"><ul><li class="page-item pager__item--next">'
    '<a href="?page=1" rel="next">Next</a></li></ul></nav>'
)


async def test_wa_returns_issuing_state_and_published_contacts(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "dfi.wa.gov"
        assert str(request.url) == WA_ROSTER_URL
        return httpx.Response(200, text=WA_PAGE)

    result = await call_adapter(
        adapter(settings, handler),
        "institutions.search",
        {"state": "WA", "name": "EXAMPLE BANK!"},
    )
    institutions = result.data["institutions"]
    assert result.data["state"] == "WA"
    assert result.data["state_name"] == "Washington"
    assert len(institutions) == 1
    record = institutions[0]
    assert record["name"] == "Example Bank"
    assert record["jurisdiction"] == "Washington"
    assert record["location"] == {"city": "Seattle", "state": "WA"}
    assert record["street"] == "1 Main Street"
    assert record["postal_code"] == "98101"
    assert record["officer"] == "Person Name"
    assert record["phone"] == "(206) 555-0100"
    assert record["website"] == "https://www.examplebank.com"
    assert record["register_url"] == WA_ROSTER_URL
    assert result.source_urls == [WA_ROSTER_URL]
    assert result.attribution == "Washington State Department of Financial Institutions"
    assert "licence" in result.license
    dumped = json.dumps(result.data) + json.dumps([p.model_dump() for p in result.primitives])
    assert "<html" not in dumped
    (organization,) = result.primitives
    assert organization.kind == "organization"
    assert organization.name == "Example Bank"
    assert organization.jurisdiction == "Washington"
    assert organization.location == "Seattle, WA"
    assert organization.attributes["officer"] == "Person Name"
    assert organization.attributes["phone"] == "(206) 555-0100"
    assert organization.url == WA_ROSTER_URL
    assert organization.identifiers == {"state": "WA", "name_normalized": "example bank"}


async def test_wa_matches_punctuation_and_superscript_names(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=WA_PAGE)

    result = await call_adapter(
        adapter(settings, handler),
        "institutions.search",
        {"state": "WA", "name": "1ST CHARTER BANK"},
    )
    record = result.data["institutions"][0]
    assert record["name"] == "1st Charter Bank"
    assert record["location"]["city"] == "Olympia"
    assert record["officer"] == "Another Name"
    assert record["email"] == "hello@charter.example"
    assert record["website"] is None


async def test_wa_only_normalizes_published_https_hostnames(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=WA_PAGE)

    result = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "WA", "name": "Script Bank"}
    )
    assert result.data["institutions"][0]["website"] is None


def test_no_match_stays_empty_after_gateway_projection(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=WA_PAGE)

    query = {
        "provider": "us-bank-charters",
        "capability": "institutions.search",
        "options": {"state": "WA", "name": "Ghost Bank"},
    }
    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    with TestClient(app) as api:
        full = api.post("/v1/scrape", json=query).raise_for_status().json()
        assert full["data"]["count"] == 0 and full["primitives"] == []
        compact = api.post("/v1/records", json={"calls": [query]}).raise_for_status().json()
        assert compact["sources"][0]["status"] == "empty"
        assert compact["record_count"] == 0


async def test_wa_unknown_name_is_honestly_empty(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=WA_PAGE)

    result = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "WA", "name": "Ghost Bank"}
    )
    assert result.data["institutions"] == []
    assert result.data["count"] == 0
    assert result.data["total"] == 0
    assert result.primitives == []


async def test_wa_shell_page_fails(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body><div id='app'></div></body></html>")

    with pytest.raises(UpstreamError, match="body field"):
        await call_adapter(
            adapter(settings, handler),
            "institutions.search",
            {"state": "WA", "name": "Example Bank"},
        )


async def test_wa_matched_entry_without_address_fails(settings) -> None:
    page = (
        '<div class="field field--name-body">'
        "<p><strong>Example Bank</strong><br>President: Bob Person</p></div>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=page)

    with pytest.raises(UpstreamError, match="head-office"):
        await call_adapter(
            adapter(settings, handler),
            "institutions.search",
            {"state": "WA", "name": "Example Bank"},
        )


async def test_wa_limit_applies_to_exact_matches(settings) -> None:
    page = WA_PAGE.replace(
        "<p><strong>1<sup>st</sup> Charter Bank</strong>",
        "<p><strong>Example Bank</strong><br>9 Other Road<br>Olympia, WA 98501<br>"
        '<a href="https://www.second-example.com">site</a></p>'
        "<p><strong>1<sup>st</sup> Charter Bank</strong>",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=page)

    result = await call_adapter(
        adapter(settings, handler),
        "institutions.search",
        {"state": "WA", "name": "Example Bank", "limit": 1},
    )
    assert result.data["count"] == 1
    assert result.data["total"] == 2
    assert result.page is not None and result.page.total == 2


async def test_wa_identity_is_stable_across_calls(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=WA_PAGE)

    first = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "WA", "name": "Example Bank"}
    )
    second = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "WA", "name": "example bank"}
    )
    assert first.primitives[0].id == second.primitives[0].id


async def test_nd_returns_primary_office_and_issuing_state(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.nd.gov"
        assert request.url.path == "/dfi/about-dfi/banks/banks-search"
        assert request.url.params["title"] == "BELL BANK"
        assert "page" not in request.url.params
        return httpx.Response(
            200,
            text=nd_page(("Bell Bank", "520 Main Ave", "Fargo, ND 58103", "https://www.bell.bank")),
        )

    result = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "ND", "name": "BELL BANK"}
    )
    record = result.data["institutions"][0]
    assert record["name"] == "Bell Bank"
    assert record["jurisdiction"] == "North Dakota"
    assert record["location"] == {"city": "Fargo", "state": "ND"}
    assert record["street"] == "520 Main Ave"
    assert record["phone"] == "7015550100"
    assert record["website"] == "https://www.bell.bank"
    assert result.data["register"]["scope_url"].endswith(
        "/frequently-asked-questions-banks-and-trusts"
    )
    dumped = json.dumps(result.data) + json.dumps([p.model_dump() for p in result.primitives])
    assert "Gilbert" not in dumped
    assert "<html" not in dumped


async def test_nd_no_matching_entry_is_honestly_empty(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text=nd_page(("Other Bank", "1 Main St", "Fargo, ND 58103", "https://other.bank"))
        )

    result = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "ND", "name": "Bell Bank"}
    )
    assert result.data["institutions"] == []
    assert len(result.source_urls) == 1
    assert result.source_urls[0].startswith(ND_ROSTER_URL)


async def test_nd_no_results_page_is_empty_not_an_error(settings) -> None:
    page = (
        '<div class="institute-search view">'
        '<form class="views-exposed-form"><input name="title" /></form></div>'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=page)

    result = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "ND", "name": "Bell Bank"}
    )
    assert result.data["institutions"] == []


async def test_nd_shell_page_fails(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><body><main></main></body></html>")

    with pytest.raises(UpstreamError, match="bank search view"):
        await call_adapter(
            adapter(settings, handler), "institutions.search", {"state": "ND", "name": "Bell Bank"}
        )


async def test_nd_follows_pager_only_when_the_exact_name_is_missing(settings) -> None:
    calls: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url)
        if request.url.params.get("page") == "1":
            return httpx.Response(
                200,
                text=nd_page(
                    ("Bell Bank", "520 Main Ave", "Fargo, ND 58103", "https://www.bell.bank")
                ),
            )
        return httpx.Response(
            200,
            text=nd_page(
                ("Other Bank", "1 Main St", "Fargo, ND 58103", "https://other.bank"),
                pager=ND_PAGER,
            ),
        )

    result = await call_adapter(
        adapter(settings, handler), "institutions.search", {"state": "ND", "name": "Bell Bank"}
    )
    assert len(calls) == 2
    assert result.data["institutions"][0]["name"] == "Bell Bank"
    assert len(result.source_urls) == 2
    assert "page=1" in result.source_urls[1]


async def test_nd_stops_at_its_bounded_page_lookup(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=nd_page(
                ("Other Bank", "1 Main St", "Fargo, ND 58103", "https://other.bank"),
                pager=ND_PAGER,
            ),
        )

    with pytest.raises(UpstreamError, match="3-page lookup limit"):
        await call_adapter(
            adapter(settings, handler), "institutions.search", {"state": "ND", "name": "Bell Bank"}
        )


async def test_nd_matched_entry_without_address_fails(settings) -> None:
    page = """<div class="institute-search view">
<form class="views-exposed-form"><input name="title" /></form>
<div class="view-content"><div class="view-grouping">
<div class="view-grouping-header"><h2>Bell Bank</h2></div>
<div class="view-grouping-content"><div class="view-grouping">
<div class="view-grouping-header"><strong>Contact Information:</strong><br>Website:
<a href="https://www.bell.bank">site</a></div>
</div></div></div></div></div>"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=page)

    with pytest.raises(UpstreamError, match="head-office"):
        await call_adapter(
            adapter(settings, handler), "institutions.search", {"state": "ND", "name": "Bell Bank"}
        )


def test_options_reject_unsupported_states_and_non_names() -> None:
    with pytest.raises(ValidationError):
        StateCharterSearchOptions.model_validate({"state": "TX", "name": "Example Bank"})
    with pytest.raises(ValidationError):
        StateCharterSearchOptions.model_validate({"state": "WA", "name": "A"})
    with pytest.raises(ValidationError):
        StateCharterSearchOptions.model_validate({"state": "WA", "name": "!!"})
    with pytest.raises(ValidationError):
        StateCharterSearchOptions.model_validate(
            {"state": "WA", "name": "Example Bank", "limit": 0}
        )
    with pytest.raises(ValidationError):
        StateCharterSearchOptions.model_validate(
            {"state": "WA", "name": "Example Bank", "limit": 21}
        )
    options = StateCharterSearchOptions.model_validate({"state": "WA", "name": "Example Bank"})
    assert options.limit == 10


def test_build_adapters_exposes_one_provider_and_capability(settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapters = build_adapters(http)
    assert [item.provider_id for item in adapters] == ["us-bank-charters"]
    descriptor = adapters[0].descriptor
    assert [capability.id for capability in descriptor.capabilities] == ["institutions.search"]
    assert adapters[0].capability("institutions.search").input_model is StateCharterSearchOptions


@pytest.mark.skipif(
    not os.environ.get("PERGAMON_LIVE_CHARTERS"),
    reason="live regulator reads are opt-in; set PERGAMON_LIVE_CHARTERS=1",
)
async def test_live_state_rosters_confirm_exact_names() -> None:
    settings = Settings(env="development", request_timeout_seconds=30, min_host_interval_seconds=0)
    http = HttpGateway(settings)
    try:
        adapter = StateChartersAdapter(http)
        expected = (("WA", "WaFd Bank", "Seattle"), ("ND", "Bell Bank", "Fargo"))
        for state, name, city in expected:
            model = StateCharterSearchOptions.model_validate({"state": state, "name": name})
            result = await adapter.execute("institutions.search", model, request_id="live")
            record = result.data["institutions"][0]
            assert record["name"] == name
            assert record["location"]["city"] == city
            assert record["jurisdiction"] in {"Washington", "North Dakota"}
    finally:
        await http.close()


@pytest.mark.parametrize(
    "body",
    [
        '<div class="rows"><div class="view-grouping"><h2>Bell Bank</h2></div></div>',
        '<div class="view-content"><div class="card"><h2>Bell Bank</h2></div></div>',
    ],
)
async def test_nd_changed_result_list_is_not_an_empty_answer(settings, body) -> None:
    page = f'<div class="institute-search view"><form></form>{body}</div>'
    with pytest.raises(UpstreamError, match="North Dakota"):
        await call_adapter(
            adapter(settings, lambda request: httpx.Response(200, text=page)),
            "institutions.search",
            {"state": "ND", "name": "Bell Bank"},
        )
