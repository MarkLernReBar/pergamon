"""What a failure promises. Case X5: does a retry help, which setting is wrong, and what is a quote.

A refused key, a missing setting and a closed network stay until somebody changes them here. A
limit, an outage and a refusal without a key can pass. Every reply is made up.
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from pergamon.app import create_app
from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import (
    AdapterResult,
    CapabilityDescriptor,
    ErrorDetail,
    ExecuteRequest,
    ProviderDescriptor,
)
from pergamon.errors import (
    InvalidOptions,
    NetworkRefused,
    PergamonError,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway, Reads, count_reads, ensure_success, note_unread
from pergamon.manifest import DeclarativeAdapter, load_manifests
from pergamon.providers import company_sites, federal_registers
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.providers.factory import build_adapters
from pergamon.providers.utils import if_read
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research

sys.path.append(str(Path(__file__).parent / "providers"))
import test_osha_violations as osha  # noqa: E402
import test_state_events as events  # noqa: E402

Reply = Callable[[httpx.Request], httpx.Response]
KEY = "made-up-token"
SOCRATA = "PERGAMON_SOCRATA_APP_TOKEN"


@pytest.fixture(autouse=True)
def _fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", staticmethod(lambda attempt: 0.0))
    monkeypatch.setattr(company_sites, "_GAP", 0.0)
    monkeypatch.setattr(events.module, "datetime", events.Clock)


def says(status: int, headers: dict[str, str] | None = None) -> Reply:
    return lambda request: httpx.Response(status, json={}, headers=headers)


def barred(request: httpx.Request) -> httpx.Response:
    raise httpx.ProxyError("403 Forbidden")


def gateway_for(settings: Settings, reply: Reply, build: Any) -> tuple[Gateway, HttpGateway]:
    http = HttpGateway(settings, transport=httpx.MockTransport(reply), resolve_dns=False)
    registry = ProviderRegistry([build(settings, http)])
    return Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache()), http


class NoOptions(BaseModel):
    pass


class TwoParts(SourceAdapter):
    """Rows of one address, with facts from a second and a third one beside them."""

    provider_id = "example-source"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._token = settings.socrata_app_token
        self._memory = Memory()
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Example",
            description="Example",
            homepage="https://example.org",
            capabilities=tuple(
                CapabilityDescriptor(id=name, summary="Rows", input_model=NoOptions)
                for name in ("rows.list", "rows.held")
            ),
        )

    async def _part(self, name: str) -> Any:
        reply = await self._http.get(
            f"https://data.example.org/{name}",
            allowed_hosts=("data.example.org",),
            headers={"X-App-Token": self._token} if self._token else None,
        )
        ensure_success(reply, provider="data.example.org")
        return reply.json()

    async def _all(self) -> list[Any]:
        return [await self._part("rows"), *[await if_read(self._part(n)) for n in ("two", "three")]]

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        held = capability_id == "rows.held"
        parts = await (self._memory.remember("all", self._all) if held else self._all())
        return AdapterResult(data={"parts": parts}, source_urls=["https://data.example.org/rows"])


GOOD = says(200)
PAST = "Wed, 21 Oct 2015 07:28:00 GMT"
LIMIT_USED_UP = {"X-RateLimit-Remaining": "0"}


@pytest.mark.parametrize("capability", ["rows.list", "rows.held"])
@pytest.mark.parametrize(
    ("token", "two", "three", "helps", "wrong"),
    [
        pytest.param(KEY, says(403), GOOD, False, [SOCRATA], id="403 with a key"),
        pytest.param(KEY, says(401), GOOD, False, [SOCRATA], id="401 with a key"),
        pytest.param(None, says(403), GOOD, True, None, id="403 without a key can pass"),
        pytest.param(KEY, says(403, {"Retry-After": "60"}), GOOD, True, None, id="names a wait"),
        pytest.param(KEY, says(403, {"Retry-After": "0"}), GOOD, False, [SOCRATA], id="no wait"),
        pytest.param(KEY, says(403, {"Retry-After": PAST}), GOOD, False, [SOCRATA], id="gone by"),
        pytest.param(KEY, says(403, LIMIT_USED_UP), GOOD, True, None, id="a used up limit"),
        pytest.param(KEY, says(503), GOOD, True, None, id="an outage"),
        pytest.param(KEY, says(403), says(503), True, [SOCRATA], id="a key and an outage"),
        pytest.param(None, barred, GOOD, False, None, id="the network here"),
        pytest.param(KEY, says(403), barred, False, [SOCRATA], id="a key and the network here"),
        pytest.param(
            KEY, says(403), says(403, {"Retry-After": "60"}), True, [SOCRATA], id="a key and a wait"
        ),
        pytest.param(
            KEY,
            says(403),
            lambda _: httpx.Response(200, text="<p>Closed</p>"),
            True,
            [SOCRATA],
            id="a key and a reply of another form",
        ),
    ],
)
async def test_x5_a_partial_answer_says_whether_the_same_call_can_complete_it(
    settings: Settings,
    capability: str,
    token: str | None,
    two: Reply,
    three: Reply,
    helps: bool,
    wrong: list[str] | None,
) -> None:
    replies = {"/rows": GOOD, "/two": two, "/three": three}
    gateway, http = gateway_for(
        settings.model_copy(update={"socrata_app_token": token}),
        lambda request: replies[request.url.path](request),
        TwoParts,
    )
    call = ExecuteRequest(provider="example-source", capability=capability)
    # The second answer of rows.held comes from memory and knows the same reason.
    for _ in range(2):
        part = await gateway.execute_coalesced(call, request_id="x5")
        assert part.partial and part.provenance.failed_reads
        assert part.provenance.retry_helps is helps
        assert part.provenance.check_settings == wrong
        assert not part.provenance.cache_hit
    read = await Research(gateway._registry, gateway, 5).read(
        RecordsRequest(calls=[RecordCall(**call.model_dump())]), "x5"
    )
    assert bool(read.retry_calls) is helps
    assert ("Try the same call again" in str(read.sources[0].limitations)) is helps
    assert (SOCRATA in str(read.sources[0].limitations)) is bool(wrong)
    assert KEY not in part.model_dump_json() + read.model_dump_json()
    if capability == "rows.list":
        replies.update({"/two": GOOD, "/three": GOOD})
        whole = await gateway.execute_coalesced(call, request_id="x5")
        assert not whole.partial and whole.provenance.retry_helps
        assert whole.provenance.check_settings is None and not whole.provenance.cache_hit
    await http.close()


@pytest.mark.parametrize(
    ("reply", "sent", "code", "retryable"),
    [
        (says(401), 1, "upstream_error", False),
        (says(403), 1, "upstream_error", False),
        (says(429), 4, "upstream_rate_limited", True),
        (says(429, {"Retry-After": "0"}), 4, "upstream_rate_limited", True),
        (says(429, {"Retry-After": "120"}), 1, "upstream_rate_limited", True),
        (says(503), 4, "upstream_error", True),
        (says(503, {"Retry-After": "120"}), 1, "upstream_error", True),
        (lambda request: httpx.Response(200, text="<p>Hello</p>"), 1, "upstream_error", True),
        (barred, 1, "network_refused", False),
    ],
)
async def test_x5_how_often_one_call_really_asks(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, reply: Reply, sent: int, code: str,
    retryable: bool,
) -> None:  # fmt: skip
    monkeypatch.setattr("pergamon.http._COOLDOWN_SAFETY_SECONDS", 0.0)
    asked: list[str] = []

    def publisher(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return reply(request)

    gateway, http = gateway_for(settings, publisher, lambda settings, http: CrossrefAdapter(http))
    call = ExecuteRequest(
        provider="crossref", capability="works.search", options={"query": "example"}
    )
    with pytest.raises(PergamonError) as caught:
        await gateway.execute_coalesced(call, request_id="x5")
    assert (len(asked), caught.value.code, caught.value.retryable) == (sent, code, retryable)
    await http.close()


class SlowThird(TwoParts):
    """The third part has a time limit of the adapter itself."""

    async def _all(self) -> list[Any]:
        parts = [await self._part("rows"), await if_read(self._part("two"))]
        try:
            async with asyncio.timeout(0.05):
                parts.append(await self._part("three"))
        except TimeoutError:
            note_unread()
        return parts


class Untold(TwoParts):
    """The adapter itself says that the same call can bring what is missing."""

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        found = await super().execute(capability_id, options, request_id=request_id)
        return AdapterResult(
            data=found.data, source_urls=found.source_urls, partial=True, retry_helps=True
        )


@pytest.mark.parametrize("build", [SlowThird, Untold])
async def test_x5_a_slow_part_beside_a_refused_key_can_come_later(
    settings: Settings, build: type[TwoParts]
) -> None:
    async def publisher(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/three":
            await asyncio.sleep(0.2)
        return httpx.Response(403 if request.url.path == "/two" else 200, json={})

    keyed = settings.model_copy(update={"socrata_app_token": KEY})
    http = HttpGateway(keyed, transport=httpx.MockTransport(publisher), resolve_dns=False)
    registry = ProviderRegistry([build(keyed, http)])
    gateway = Gateway(settings=keyed, registry=registry, http=http, cache=MemoryCache())
    call = ExecuteRequest(provider="example-source", capability="rows.list")
    part = await gateway.execute_coalesced(call, request_id="x5")
    assert part.partial and part.provenance.retry_helps
    assert part.provenance.check_settings == [SOCRATA]
    await http.close()


# One error of these stands for many addresses. The first two send the key.
MANY: list[tuple[str, str, dict[str, Any]]] = [
    ("hotel-operators", "hotels.planned", {}),
    (
        "industry-directories",
        "listings.search",
        {"industry": "tree services", "place": "Seattle, WA"},
    ),
    ("trust-center", "subprocessors.inspect", {"domain": "acme.example"}),
    ("job-ad-tools", "boards.find", {"company": "acme.example"}),
]


@pytest.mark.parametrize(
    ("asked", "reply", "retryable", "told"),
    [
        *[(one, says(403), False, {"check_setting": SOCRATA}) for one in MANY[:2]],
        *[(one, says(503), True, {}) for one in MANY[:2]],
        *[(one, barred, False, {"network_refused": True}) for one in MANY],
    ],
)
async def test_x5_one_error_for_many_parts_says_what_its_parts_say(
    settings: Settings,
    asked: tuple[str, str, dict[str, Any]],
    reply: Reply,
    retryable: bool,
    told: dict[str, Any],
) -> None:
    keyed = settings.model_copy(update={"socrata_app_token": KEY})
    http = HttpGateway(keyed, transport=httpx.MockTransport(reply), resolve_dns=False)
    registry = ProviderRegistry(build_adapters(keyed, http))
    gateway = Gateway(settings=keyed, registry=registry, http=http, cache=MemoryCache())
    call = RecordCall(provider=asked[0], capability=asked[1], options=asked[2])
    read = await Research(registry, gateway, 20).read(RecordsRequest(calls=[call]), "x5")
    error = read.sources[0].error
    assert error and (error.code, error.retryable) == ("upstream_error", retryable)
    assert bool(read.retry_calls) is retryable
    if asked[0] == "industry-directories":
        # The list of the parts stays as it is, beside what to change or alone.
        parts = error.details if retryable else cast(Any, error.details)["errors"]
        assert isinstance(parts, list) and all("directory" in cast(Any, one) for one in parts)
    if told:
        assert isinstance(error.details, dict) and told.items() <= error.details.items()
        assert ("check_setting" in error.details) is ("check_setting" in told)
    await http.close()


async def test_x5_every_setting_with_the_same_key_is_named(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One key of api.data.gov opens several services, so nobody can say which setting is wrong."""
    names = ["PERGAMON_NPS_API_KEY", "PERGAMON_REGULATIONS_API_KEY"]
    for name in names:
        monkeypatch.setenv(name, KEY)
    parks = next(m for m in load_manifests() if m.id == "nps")
    gateway, http = gateway_for(
        settings, says(403), lambda settings, http: DeclarativeAdapter(parks, http)
    )
    call = ExecuteRequest(provider="nps", capability="parks.search", options={"query": "example"})
    with pytest.raises(UpstreamRejected) as caught:
        await gateway.execute_coalesced(call, request_id="x5")
    assert isinstance(caught.value.details, dict)
    assert caught.value.details["check_setting"] == names[0]
    assert caught.value.details["check_settings"] == names
    # The key can be right and have no access to this table, so nothing is claimed about it.
    assert caught.value.message == (
        f"nps returned HTTP 403 to a call with the key in {' and '.join(names)}, so check it"
    )
    await http.close()


async def test_x5_a_search_word_that_equals_a_key_is_no_key(settings: Settings) -> None:
    keyed = settings.model_copy(update={"dol_api_key": "example"})
    gateway, http = gateway_for(keyed, says(403), lambda settings, http: CrossrefAdapter(http))
    call = ExecuteRequest(
        provider="crossref", capability="works.search", options={"query": "an example"}
    )
    with pytest.raises(UpstreamRejected) as caught:
        await gateway.execute_coalesced(call, request_id="x5")
    assert "check_setting" not in str(caught.value.details)
    assert "PERGAMON_DOL_API_KEY" not in caught.value.message
    await http.close()


@pytest.mark.parametrize(
    ("status", "asks", "wait"), [(429, "0", None), (503, "0", None), (429, "60", 60)]
)
async def test_x5_a_wait_of_zero_seconds_is_no_wait(
    settings: Settings, status: int, asks: str, wait: int | None
) -> None:
    gateway, http = gateway_for(
        settings,
        says(status, {"Retry-After": asks}),
        lambda settings, http: CrossrefAdapter(http),
    )
    call = ExecuteRequest(provider="crossref", capability="works.search", options={"query": "x"})
    with pytest.raises(PergamonError) as caught:
        await gateway.execute_coalesced(call, request_id="x5")
    assert (caught.value.headers or {}).get("Retry-After") == (str(wait) if wait else None)
    await http.close()


async def test_x5_a_second_page_behind_a_closed_proxy_is_not_worth_a_retry(
    settings: Settings,
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        return page("<p>We have 14 locations.</p>") if request.url.path == "/" else barred(request)

    gateway, http = gateway_for(
        settings, reply, lambda settings, http: company_sites.CompanySitesAdapter(http)
    )
    call = ExecuteRequest(
        provider="company-site", capability="claims.read", options={"domain": "acme.example"}
    )
    part = await gateway.execute_coalesced(call, request_id="x5")
    assert part.partial and part.data["claims"] and not part.provenance.retry_helps
    assert part.data["pages_not_read"][0]["reason"] == "network_blocked"
    await http.close()


@pytest.mark.parametrize(
    ("status", "wait"), [(401, ""), (403, ""), (403, "0"), (403, "Thu, 01 Jan 2026 00:00:00 GMT")]
)
async def test_x5_a_refused_key_is_named_in_the_error_and_never_shown(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, status: int, wait: str
) -> None:
    """An adapter can word its own error. The name of the setting stays in the details.

    A wait of zero or one that is over is no wait, so the reply is no passing block."""
    monkeypatch.setenv("PERGAMON_COURTLISTENER_TOKEN", KEY)
    opinions = next(m for m in load_manifests() if m.id == "courtlistener")
    cases: list[tuple[str, type[PergamonError], Any, dict[str, Any]]] = [
        (
            "PERGAMON_COURTLISTENER_TOKEN",
            UpstreamRejected,
            lambda settings, http: DeclarativeAdapter(opinions, http),
            {"provider": "courtlistener", "capability": "opinions.search"}
            | {"options": {"query": "example"}},
        ),
        (
            "PERGAMON_SAM_API_KEY",
            InvalidOptions,
            lambda settings, http: next(
                a
                for a in federal_registers.build_adapters(settings, http)
                if a.provider_id == "sam-gov"
            ),
            {"provider": "sam-gov", "capability": "contractors.search"}
            | {"options": {"name": "Example Company"}},
        ),
    ]
    for setting, kind, build, call in cases:
        keyed = settings.model_copy(update={"sam_api_key": f"{KEY}-2"})
        gateway, http = gateway_for(keyed, says(status, {"Retry-After": wait}), build)
        with pytest.raises(kind) as caught:
            await gateway.execute_coalesced(ExecuteRequest(**call), request_id="x5")
        told = ErrorDetail.from_exception(caught.value)
        assert isinstance(told.details, dict) and told.details["check_setting"] == setting
        assert setting in told.message and not told.retryable
        assert KEY not in told.model_dump_json()
        await http.close()


async def test_x5_one_register_that_refuses_the_token_leaves_the_others(settings: Settings) -> None:
    def publisher(request: httpx.Request) -> httpx.Response:
        if events.NY_FILINGS in str(request.url):
            return httpx.Response(403, json={"message": "Invalid app_token specified"})
        return events.Portals()(request)

    call = RecordCall(
        provider="state-company-registers",
        capability="events.search",
        options={"event": "merger"},
    )
    keyed = settings.model_copy(update={"socrata_app_token": KEY})
    gateway, http = gateway_for(keyed, publisher, lambda *given: events.build_adapters(*given)[0])
    full = await gateway.execute_coalesced(call, request_id="x5")
    assert full.partial and not full.provenance.retry_helps
    assert {row["register_state"] for row in full.data["events"]} == {"CO", "CT"}
    read = await Research(gateway._registry, gateway, 5).read(RecordsRequest(calls=[call]), "x5")
    assert read.status == "partial" and not read.retry_calls
    assert SOCRATA in str(read.sources[0].limitations)
    await http.close()


async def test_x5_a_register_that_sent_another_form_beside_a_refused_token_can_answer_later(
    settings: Settings,
) -> None:
    def publisher(request: httpx.Request) -> httpx.Response:
        if events.NY_FILINGS in str(request.url):
            return httpx.Response(403, json={"message": "Invalid app_token specified"})
        if request.url.host == "data.colorado.gov":
            return httpx.Response(200, text="<p>Closed for maintenance</p>")
        return events.Portals()(request)

    call = ExecuteRequest(
        provider="state-company-registers",
        capability="events.search",
        options={"event": "merger"},
    )
    keyed = settings.model_copy(update={"socrata_app_token": KEY})
    gateway, http = gateway_for(keyed, publisher, lambda *given: events.build_adapters(*given)[0])
    part = await gateway.execute_coalesced(call, request_id="x5")
    assert {row["register_state"] for row in part.data["events"]} == {"CT"}
    assert part.partial and part.provenance.retry_helps
    assert part.provenance.check_settings == [SOCRATA]
    await http.close()


def test_x5_a_part_counts_by_the_error_that_explains_it() -> None:
    wrong_key = UpstreamRejected("No", details={"check_setting": "PERGAMON_A_KEY"})
    worded = UpstreamError("Rows could not be read")
    worded.__cause__ = wrong_key
    closed, slow = NetworkRefused("No"), UpstreamError("Too slow")
    for errors, needs_a_change in (
        ([wrong_key], True),
        ([worded, closed], True),
        ([worded, slow], False),
        ([slow], False),
        ([], False),
    ):
        with count_reads() as reads:
            note_unread(errors=errors)
        assert (reads.failed, reads.needs_a_change) == (1, needs_a_change)
    with count_reads() as reads:
        try:
            raise worded
        except UpstreamError:
            note_unread()  # Here the error is known.
    assert reads.needs_a_change and reads.refused == {"PERGAMON_A_KEY"}


async def test_x5_older_inspections_behind_a_wrong_key_need_the_key(settings: Settings) -> None:
    blobs = osha.files()

    def publisher(request: httpx.Request) -> httpx.Response:
        if request.url.host == "apiprod.dol.gov":
            return httpx.Response(401, json={})
        return osha.ranged(request, blobs)

    keyed = settings.model_copy(update={"dol_api_key": KEY})
    gateway, http = gateway_for(keyed, publisher, osha.osha.OshaViolationsAdapter)
    call = ExecuteRequest(
        provider="osha-violations",
        capability="inspections.search",
        options={"state": "OH", "opened_from": "2010-01-01"},
    )
    part = await gateway.execute_coalesced(call, request_id="x5")
    assert part.data["inspections"] and part.partial and not part.provenance.retry_helps
    assert part.provenance.check_settings == ["PERGAMON_DOL_API_KEY"]
    assert "Check PERGAMON_DOL_API_KEY" in part.data["note"]
    await http.close()


# What is a quote of a website, and what is only a word about the read

FILLER = "<p>Read on to learn how a visit is planned and what happens after the first call.</p>" * 6
SHELL = "<title>Acme</title><div id='root'></div><script src='/main.js'></script>"


def page(body: str) -> httpx.Response:
    text = f"<title>Acme</title><a href='/about'>About us</a><main>{body}{FILLER}</main>"
    return httpx.Response(200, html=f"<html><body>{text}</body></html>")


def ask_site(settings: Settings, reply: Reply, capability: str) -> tuple[Any, Any]:
    call = {
        "provider": "company-site",
        "capability": capability,
        "options": {"domain": "acme.example"},
    }
    app = create_app(settings, http_transport=httpx.MockTransport(reply), resolve_dns=False)
    with TestClient(app) as api:
        full = api.post("/v1/scrape", json=call).json()
        return full, api.post("/v1/records", json={"calls": [call]}).json()


@pytest.mark.parametrize("capability", ["claims.read", "site.software"])
@pytest.mark.parametrize(
    ("reply", "statuses"),
    [
        pytest.param(says(403), {"refused"}, id="refused"),
        pytest.param(lambda _: httpx.Response(200, html=SHELL), {"script_only"}, id="script"),
        pytest.param(
            lambda _: httpx.Response(301, headers={"location": "https://newname.example/"}),
            {"moved"},
            id="moved",
        ),
        pytest.param(
            lambda request: page("<p>Hello.</p>") if request.url.path == "/" else says(403)(None),
            {"partly_read", "no_sign_found"},
            id="one page refused",
        ),
        pytest.param(
            lambda _: page("<p>Hello.</p>"), {"no_statement_found", "no_sign_found"}, id="nothing"
        ),
    ],
)
def test_x5_a_word_about_the_read_is_marked_and_no_quote(
    settings: Settings, capability: str, reply: Reply, statuses: set[str]
) -> None:
    full, short = ask_site(settings, reply, capability)
    assert full["data"]["status"] in statuses
    [item] = full["primitives"]
    [record] = short["sources"][0]["records"]
    for facts in (item, record["facts"]):
        assert facts["metric"] == "status" and facts["value"] == full["data"]["status"]
        assert facts["dimensions"]["read_status_only"] is True
        assert "quote" not in facts["dimensions"]
    assert item["title"] == record["title"] and item["title"].endswith("Not a quote.")
    assert not full["data"].get("claims")


def test_x5_claims_of_good_pages_stay_when_one_page_refused(settings: Settings) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/":
            return httpx.Response(403)
        return page("<p>We have 14 locations.</p>")

    full, short = ask_site(settings, reply, "claims.read")
    assert full["data"]["status"] == "found" and full["partial"]
    [claim] = full["data"]["claims"]
    assert (claim["quote"], claim["page_url"]) == ("We have 14 locations.", "https://acme.example/")
    assert full["data"]["pages_not_read"] == [
        {"url": "https://acme.example/about", "reason": "refused"}
    ]
    [item] = full["primitives"]
    [record] = short["sources"][0]["records"]
    for facts in (item["dimensions"], record["facts"]["dimensions"]):
        assert facts["quote"] == claim["quote"] and facts["status"] == "stated"
        assert facts["found_in"] == claim["found_in"] and "read_status_only" not in facts
    assert item["url"] == record["url"] == claim["page_url"]
    assert short["status"] == "partial" and short["retry_calls"]
    assert "acme.example: refused" not in json.dumps([full, short])


async def test_x5_a_site_behind_a_closed_proxy_is_not_worth_a_retry(settings: Settings) -> None:
    gateway, http = gateway_for(
        settings, barred, lambda settings, http: company_sites.CompanySitesAdapter(http)
    )
    call = ExecuteRequest(
        provider="company-site", capability="claims.read", options={"domain": "acme.example"}
    )
    with pytest.raises(NetworkRefused) as caught:
        await gateway.execute_coalesced(call, request_id="x5")
    assert caught.value.code == "network_refused" and not caught.value.retryable
    assert isinstance(caught.value.details, dict)
    assert caught.value.details["reason"] == "network_blocked"
    await http.close()


def test_x5_an_error_in_other_words_still_names_the_closed_network() -> None:
    error = UpstreamError("PeeringDB could not be read")
    error.__cause__ = NetworkRefused("closed")
    Gateway._name_change(error, Reads())
    assert not error.retryable and error.details == {"network_refused": True}
    # A source that asks for a wait can answer later, whatever its other parts met.
    limit = UpstreamRateLimited("Wait a minute", retry_after=60)
    Gateway._name_change(limit, Reads(failed=1, barred=True))
    assert limit.retryable and limit.details is None
