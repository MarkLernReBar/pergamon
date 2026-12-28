from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pergamon.app import create_app
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, count_reads
from pergamon.providers import company_sites
from pergamon.providers.job_tools import _read_address, build_adapters

# Every company, code and ad here is made up.
CODE = "11111111-2222-4333-8444-555555555555"
UKG = f"recruiting2.ultipro.com/BRA1000BRAM/{CODE}"
FIND, MENTIONED = "boards.find", "tools.mentioned"
Handler = Callable[[httpx.Request], httpx.Response]
SPLUNK = "<h3>Duties</h3><ul><li>Monitor alerts in our Splunk platform.</li></ul>"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


async def _ask(settings, handler: Handler, capability: str, options: dict[str, Any]):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


def _page(body: str) -> httpx.Response:
    words = "Bramblewick builds and repairs small boats for harbours along the coast. " * 12
    text = f"<html><head><title>Bramblewick</title></head><body><p>{words}</p>{body}</body></html>"
    return httpx.Response(200, text=text, headers={"content-type": "text/html"})


def _site(pages: dict[str, str], more: Handler | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host.removeprefix("www.") == "bramblewick.example.com":
            body = pages.get(request.url.path)
            return httpx.Response(404) if body is None else _page(body)
        return more(request) if more else httpx.Response(404)

    return handler


HOME = "bramblewick.example.com"
CAREERS = {"/": '<a href="/careers">Careers</a>'}


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (
            f"https://recruiting.paylocity.com/recruiting/jobs/All/{CODE}/Bramblewick",
            ("paylocity", CODE),
        ),
        (
            "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
            f"?cid={CODE}&ccId=19000101_000001&lang=en_US",
            ("adp", f"{CODE}:19000101_000001"),
        ),
        (f"https://workforcenow.adp.com/x/recruitment.html?cid={CODE}", ("adp", CODE)),
        (
            "https://abcd.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/jobs",
            ("oracle", "abcd.fa.us2/CX_1"),
        ),
        (
            "https://abcd.fa.ocs.oraclecloud.com/hcmUI/CandidateExperience/en/sites/Jobs",
            ("oracle", "abcd.fa.ocs/Jobs"),
        ),
        (
            f"https://recruiting2.ultipro.com/BRA1000BRAM/JobBoard/{CODE}/?q=&o=postedDateDesc",
            ("ukg", UKG),
        ),
    ],
)
def test_addresses_of_hosted_boards_are_known(address: str, expected: tuple[str, str]) -> None:
    assert _read_address(address) == expected


@pytest.mark.parametrize(
    "address",
    [
        "https://workforcenow.adp.com/recruitment.html?cid=nonsense",
        "https://recruiting.paylocity.com/recruiting/jobs/Details/123",
        "https://abcd.fa.us2.oraclecloud.com/hcmUI/faces",
    ],
)
def test_other_addresses_on_those_hosts_are_no_board(address: str) -> None:
    with pytest.raises(InvalidOptions):
        _read_address(address)


async def test_the_careers_page_leads_to_the_board(settings) -> None:
    link = '<a href="https://jobs.ashbyhq.com/Bramblewick%20Boats/abc">Boat builder</a>'
    result = await _ask(
        settings, _site({**CAREERS, "/careers": link}), FIND, {"company": f"https://www.{HOME}/"}
    )
    row = result.data["boards"][0]
    assert (row["board"], row["account"]) == ("ashby", "Bramblewick Boats")
    assert row["found_on"].endswith("/careers")
    assert result.data["count"] == len(result.primitives) == 1
    assert "was found on" in result.data["note"]


async def test_a_system_no_reader_covers_is_named(settings) -> None:
    link = '<a href="https://careers-bramblewick.icims.com/jobs/search">Open positions</a>'
    pages = {**CAREERS, "/careers": link}
    result = await _ask(settings, _site(pages), FIND, {"company": HOME})
    assert result.data["count"] == 0
    assert result.data["other_systems"][0]["system"] == "iCIMS"
    with pytest.raises(ResourceNotFound, match="iCIMS"):
        await _ask(settings, _site(pages), MENTIONED, {"company": HOME})


def _ashby(text: str) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/posting-api/job-board/bramblewick":
            job = {
                "id": "a1",
                "title": "Analyst",
                "jobUrl": "https://jobs.ashbyhq.com/bramblewick/a1",
                "publishedAt": "2026-11-02T00:00:00Z",
                "descriptionHtml": text,
            }
            return httpx.Response(200, json={"apiVersion": "1", "jobs": [job]})
        return httpx.Response(404)

    return handler


async def test_a_board_of_the_same_name_needs_ads_that_name_the_site(settings) -> None:
    pages = {**CAREERS, "/careers": "<p>We hire.</p>"}
    ours = _ashby(f"{SPLUNK}<p>Write to jobs@{HOME}.</p>")
    result = await _ask(settings, _site(pages, ours), MENTIONED, {"company": HOME})
    assert (result.data["board"], result.data["account"]) == ("ashby", "bramblewick")
    assert result.data["products"][0]["product"] == "Splunk"
    assert f"has ads that name {HOME}" in result.data["note"]

    theirs = _site(pages, _ashby(SPLUNK))
    result = await _ask(settings, theirs, FIND, {"company": HOME})
    assert result.data["boards"] == []
    assert result.data["possible_boards"][0]["account"] == "bramblewick"
    with pytest.raises(ResourceNotFound, match="may belong to another company"):
        await _ask(settings, theirs, MENTIONED, {"company": HOME})


async def test_a_bare_name_works_only_when_one_board_has_it(settings) -> None:
    result = await _ask(settings, _ashby(SPLUNK), MENTIONED, {"company": "Bramblewick, Inc."})
    assert result.data["board"] == "ashby"
    assert "by the name bramblewick alone" in result.data["note"]

    def both(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.lever.co" and request.url.path.endswith("/bramblewick"):
            post = {
                "id": "l1",
                "text": "Cook",
                "hostedUrl": "https://jobs.lever.co/bramblewick/l1",
                "descriptionPlain": "You cook.",
                "createdAt": 1_790_000_000_000,
            }
            return httpx.Response(200, json=[post])
        return _ashby(SPLUNK)(request)

    with pytest.raises(InvalidOptions, match="More than one board"):
        await _ask(settings, both, MENTIONED, {"company": "Bramblewick"})

    def nothing(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(ResourceNotFound, match="give the company's website"):
        await _ask(settings, nothing, MENTIONED, {"company": "Bramblewick"})


@pytest.mark.parametrize(
    "options", [{}, {"company": "x.com", "account": "x"}, {"company": "x.com", "board": "lever"}]
)
async def test_one_employer_is_asked_for(settings, options) -> None:
    with pytest.raises(ValidationError):
        await _ask(settings, lambda _: httpx.Response(404), MENTIONED, options)


def _paylocity(request: httpx.Request) -> httpx.Response:
    if request.url.path.startswith("/recruiting/jobs/All/"):
        jobs = [
            {
                "JobId": number,
                "JobTitle": title,
                "PublishedDate": "2026-11-02T10:00:00Z",
                "HiringDepartment": "IT",
                "JobLocation": {"City": "Dover", "State": "DE"},
            }
            for number, title in ((7, "Security Analyst"), (8, "Cook"))
        ]
        data = json.dumps({"ModuleTitle": "x", "Jobs": jobs})
        return httpx.Response(200, text=f"<script>window.pageData = {data};</script>")
    ad = {
        "@type": "JobPosting",
        "title": "Security Analyst",
        "datePosted": "2026-11-02",
        "hiringOrganization": {"name": "Bramblewick &amp; Sons"},
        "description": SPLUNK if request.url.path.endswith("/7") else "<p>You cook.</p>",
    }
    return httpx.Response(200, text=f'<script type="application/ld+json">{json.dumps(ad)}</script>')


def _adp(request: httpx.Request) -> httpx.Response:
    assert (request.url.params["cid"], request.url.params["ccId"]) == (CODE, "19_1")
    row = {
        "itemID": "9_1",
        "requisitionTitle": "Security Analyst",
        "postDate": "2026-11-02T10:00:00.000-05:00",
        "requisitionLocations": [{"nameCode": {"shortName": "Dover, DE, US"}}],
    }
    if request.url.path.endswith("/9_1"):
        return httpx.Response(200, json=row | {"requisitionDescription": SPLUNK})
    return httpx.Response(200, json={"jobRequisitions": [row], "meta": {"totalNumber": 1}})


def _oracle(request: httpx.Request) -> httpx.Response:
    row = {"Id": "5", "Title": "Security Analyst", "PostedDate": "2026-11-02"}
    row["PrimaryLocation"] = "Dover, DE, United States"
    if request.url.path.endswith("Details"):
        assert request.url.params["finder"] == 'ById;Id="5",siteNumber=CX_1'
        item = row | {"ExternalDescriptionStr": SPLUNK, "ExternalQualificationsStr": None}
        return httpx.Response(200, json={"items": [item]})
    assert request.url.params["finder"].startswith("findReqs;siteNumber=CX_1,limit=100,offset=0")
    return httpx.Response(200, json={"items": [{"TotalJobsCount": 1, "requisitionList": [row]}]})


def _ukg(request: httpx.Request) -> httpx.Response:
    row = {"Id": "u5", "Title": "Security Analyst", "PostedDate": "2026-11-02T10:00:00Z"}
    row |= {"Locations": [{"Address": {"City": "Dover", "State": {"Code": "DE"}}}]}
    if request.method == "POST":
        assert request.url.path == f"/BRA1000BRAM/JobBoard/{CODE}/JobBoardView/LoadSearchResults"
        return httpx.Response(200, json={"opportunities": [row], "totalCount": 1})
    assert request.url.params["opportunityId"] == "u5"
    ad = json.dumps(row | {"Description": SPLUNK})
    return httpx.Response(200, text=f"<script>new US.CandidateOpportunityDetail({ad});</script>")


@pytest.mark.parametrize(
    ("board", "account", "handler", "ads"),
    [
        ("paylocity", CODE, _paylocity, 2),
        ("adp", f"{CODE}:19_1", _adp, 1),
        ("oracle", "abcd.fa.us2/CX_1", _oracle, 1),
        ("ukg", UKG, _ukg, 1),
    ],
)
async def test_hosted_boards_are_read(settings, board, account, handler, ads) -> None:
    result = await _ask(settings, handler, MENTIONED, {"board": board, "account": account})
    data = result.data
    assert (data["ads_read"], data["ads_open"], data["read_every_ad"]) == (ads, ads, True)
    row = data["products"][0]
    assert (row["product"], row["how_named"]) == ("Splunk", "used_here")
    assert (row["job_title"], row["posted"][:10]) == ("Security Analyst", "2026-11-02")
    assert "Dover, DE" in str(row["location"])
    if board == "paylocity":
        assert data["company"] == "Bramblewick & Sons"


async def test_a_large_oracle_board_is_searched_for_the_ads_worth_opening(settings) -> None:
    words: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        finder = request.url.params["finder"]
        if request.url.path.endswith("Details"):
            return _oracle(request)
        word = re.search(r'keyword="([^"]+)"', finder)
        rows = [{"Id": str(n), "Title": "Cook"} for n in range(100, 200)]
        if word:
            words.append(word[1])
            rows = [{"Id": "5", "Title": "Security Analyst"}] if "Splunk" in word[1] else []
        found = {"TotalJobsCount": 900, "requisitionList": rows}
        return httpx.Response(200, json={"items": [found]})

    options = {"account": "abcd.fa.us2/CX_1", "products": ["Splunk"], "max_ads": 1}
    result = await _ask(settings, handler, MENTIONED, options)
    assert words
    assert (result.data["ads_open"], result.data["ads_read"]) == (900, 1)
    assert result.data["products"][0]["product"] == "Splunk"
    assert "searching Oracle Recruiting" in result.data["note"]


@pytest.mark.parametrize(
    ("board", "account"),
    [("paylocity", CODE), ("adp", CODE), ("oracle", "abcd.fa.us2/CX_1"), ("ukg", UKG)],
)
@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, text="<html>Down for repairs</html>"),
        httpx.Response(200, json={"items": [], "meta": None}),
    ],
)
async def test_foreign_replies_raise(settings, board, account, reply) -> None:
    with pytest.raises(UpstreamError):
        await _ask(settings, lambda _: reply, MENTIONED, {"board": board, "account": account})


@pytest.mark.parametrize("board", ["paylocity", "adp", "oracle", "ukg"])
async def test_a_wrong_account_says_how_accounts_look(settings, board) -> None:
    with pytest.raises(InvalidOptions):
        await _ask(
            settings,
            lambda _: httpx.Response(200),
            MENTIONED,
            {"board": board, "account": "bramblewick"},
        )


async def test_a_heading_and_another_product_are_not_software(settings) -> None:
    text = "<h3>SUCCESS FACTORS</h3><ul><li>You care.</li></ul><p>Shops run Shopware here.</p>"
    text += "<p>No follow-up drug testing under any SAP process.</p>"
    result = await _ask(settings, _ashby(text), MENTIONED, {"company": "Bramblewick"})
    assert result.data["products"] == []


@pytest.mark.parametrize("capability", [FIND, MENTIONED])
@pytest.mark.parametrize(
    "reply",
    [httpx.Response(403), httpx.Response(200, json={"status": "ok"}), httpx.Response(200, json={})],
)
async def test_a_website_that_cannot_be_read_is_no_answer_about_its_board(
    settings, capability, reply
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host.removeprefix("www.") != HOME:
            return httpx.Response(404)
        return httpx.Response(reply.status_code, headers=reply.headers, content=reply.content)

    with pytest.raises(UpstreamError, match="says nothing about its job board"):
        await _ask(settings, handler, capability, {"company": HOME})


async def test_a_board_that_does_not_answer_is_named(settings) -> None:
    """A busy Greenhouse does not show that the company has no board there."""

    def busy(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500 if "greenhouse" in request.url.host else 404)

    with pytest.raises(UpstreamError, match="Greenhouse did not answer"):
        await _ask(settings, busy, FIND, {"company": "Bramblewick"})
    found = await _ask(settings, _site(CAREERS | {"/careers": ""}, busy), FIND, {"company": HOME})
    assert found.data["boards"] == []
    assert "Greenhouse did not answer" in found.data["note"]


def _fails(kind: str, request: httpx.Request) -> httpx.Response:
    if kind == "timeout":
        raise httpx.ReadTimeout("late", request=request)
    if kind == "reset":
        raise httpx.ReadError("reset", request=request)
    return httpx.Response(int(kind), text="Down")


@pytest.mark.parametrize("kind", ["503", "500", "timeout", "reset"])
@pytest.mark.parametrize("deep", [False, True])
def test_a_careers_page_that_does_not_answer_is_no_missing_board(
    settings, kind: str, deep: bool
) -> None:
    """X5 and X7. The page that names the board is down, right behind the home page or one later."""
    down = [True]
    board = '<a href="https://jobs.ashbyhq.com/bramblewick">Open jobs</a>'
    pages = {**CAREERS, "/careers": board}
    if deep:
        pages |= {"/careers": '<a href="/careers/jobs">See open jobs</a>', "/careers/jobs": board}
    last = "/careers/jobs" if deep else "/careers"
    site = _site(pages, _ashby(f"{SPLUNK}<p>Write to jobs@{HOME}.</p>"))

    def handler(request: httpx.Request) -> httpx.Response:
        if down[0] and request.url.path == last:
            return _fails(kind, request)
        if down[0] and request.url.host == "api.ashbyhq.com":
            return httpx.Response(404)
        return site(request)

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    call = {"provider": "job-ad-tools", "capability": FIND, "options": {"company": HOME}}
    with TestClient(app) as client:
        reply = client.post("/v1/scrape", json=call).json()
        assert reply["data"]["boards"] == [] and reply["provenance"]["failed_reads"] > 0
        assert f"https://{HOME}{last} was not read because" in reply["data"]["note"]
        assert "No careers page was found" not in reply["data"]["note"]
        error = client.post("/v1/scrape", json=call | {"capability": MENTIONED}).json()["error"]
        assert error["code"] == "upstream_error" and error["retryable"] is True
        down[0] = False
        reply = client.post("/v1/scrape", json=call).json()
        assert reply["data"]["count"] == 1 and reply["provenance"]["cache_hit"] is False
        assert reply["provenance"]["failed_reads"] == 0
        # A good answer outlives a later read that fails.
        down[0] = True
        worse = client.post("/v1/scrape", json=call | {"cache_ttl_seconds": 0}).json()
        assert worse["data"]["count"] == 0
        assert client.post("/v1/scrape", json=call).json()["data"]["count"] == 1


async def test_a_guessed_site_that_does_not_exist_leaves_no_hole(settings) -> None:
    """Most companies have no careers.example.com, so a whole answer must not carry a mark."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.host)
        if request.url.host in (f"careers.{HOME}", f"jobs.{HOME}"):
            raise httpx.ConnectError("no such name", request=request)
        return _site({"/": "<p>We build boats.</p>"})(request)

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    call = {"provider": "job-ad-tools", "capability": FIND, "options": {"company": HOME}}
    with TestClient(app) as client:
        reply = client.post("/v1/scrape", json=call).json()
    assert f"careers.{HOME}" in asked
    assert reply["provenance"]["failed_reads"] == 0
    assert "No careers page was found" in reply["data"]["note"]


CAREERS_SITE = f"careers.{HOME}"


@pytest.mark.parametrize("kind", ["503", "timeout", "403", "too_large"])
def test_a_home_page_that_does_not_answer_is_no_missing_board(
    settings, monkeypatch, kind: str
) -> None:
    """X5. A careers site at a guessed address answers and names no board. The home page is the one
    that would lead to it."""
    monkeypatch.setattr(company_sites, "_MAX_BYTES", 5_000)
    down = [True]
    site = _site(
        {"/": '<a href="https://jobs.ashbyhq.com/bramblewick">Jobs</a>'},
        lambda request: _page("") if request.url.host == CAREERS_SITE else httpx.Response(404),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if down[0] and request.url.host.removeprefix("www.") == HOME:
            return _page("x" * 9_000) if kind == "too_large" else _fails(kind, request)
        return site(request)

    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    call = {"provider": "job-ad-tools", "capability": FIND, "options": {"company": HOME}}
    with TestClient(app) as client:
        reply = client.post("/v1/scrape", json=call).json()
        assert reply["data"]["careers_page"] == f"https://{CAREERS_SITE}/"
        assert reply["data"]["boards"] == [] and reply["provenance"]["failed_reads"] > 0
        assert f"https://{HOME}/ was not read because" in reply["data"]["note"]
        records = client.post("/v1/records", json={"calls": [call]}).json()
        assert records["status"] != "empty" and records["sources"][0]["incomplete"] is True
        error = client.post("/v1/scrape", json=call | {"capability": MENTIONED}).json()["error"]
        assert error["code"] == "upstream_error"
        assert error["retryable"] is (kind != "too_large")
        down[0] = False
        reply = client.post("/v1/scrape", json=call).json()
    assert reply["provenance"]["cache_hit"] is False
    if kind != "403":  # A refusal is respected for an hour, and it still counts as a failed read.
        assert reply["data"]["count"] == 1 and reply["provenance"]["failed_reads"] == 0
    else:
        assert reply["provenance"]["failed_reads"] > 0


@pytest.mark.parametrize("home", ["script", "missing", "parked"])
async def test_a_home_page_that_answered_leaves_no_hole(settings, home: str) -> None:
    """The careers page was read and the home page said what it has, so nothing is left to try."""
    pages = {
        "script": '<html><body><div id="root"></div><script src="/a.js"></script></body></html>',
        "parked": "<html><title>For sale</title><body>This domain is for sale.</body></html>",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == CAREERS_SITE:
            return _page("")
        if request.url.host.removeprefix("www.") == HOME and home in pages:
            if request.url.path == "/":
                return httpx.Response(200, html=pages[home])
        return httpx.Response(404)

    with count_reads() as reads:
        found = await _ask(settings, handler, FIND, {"company": HOME})
    assert found.data["careers_page"] == f"https://{CAREERS_SITE}/"
    assert found.data["count"] == 0 and not reads.failed


async def test_a_system_found_without_the_home_page_is_an_answer(settings) -> None:
    link = '<a href="https://careers-bramblewick.icims.com/jobs/search">Open positions</a>'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == CAREERS_SITE:
            return _page(link)
        return httpx.Response(403 if request.url.path == "/" else 404)

    with count_reads() as reads:
        found = await _ask(settings, handler, FIND, {"company": HOME})
    assert found.data["other_systems"][0]["system"] == "iCIMS" and not reads.failed
    assert f"https://{HOME}/ was not read because" in found.data["note"]


@pytest.mark.parametrize("kind", ["large", "text", "loop"])
async def test_a_linked_careers_page_that_cannot_be_read_is_no_missing_board(
    settings, monkeypatch, kind: str
) -> None:
    """X5. The page exists and was not read, and the same call would fail again."""
    monkeypatch.setattr(company_sites, "_MAX_BYTES", 5_000)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/careers":
            return _site(CAREERS)(request)
        if kind == "large":
            return _page("x" * 9_000)
        if kind == "loop":
            return httpx.Response(302, headers={"location": str(request.url)})
        return httpx.Response(200, content=b"%PDF", headers={"content-type": "application/pdf"})

    with count_reads() as reads:
        found = await _ask(settings, handler, FIND, {"company": HOME})
        assert found.data["count"] == 0 and reads.failed
    with pytest.raises(UpstreamError, match="/careers was not read because") as error:
        await _ask(settings, handler, MENTIONED, {"company": HOME})
    assert error.value.retryable is False


async def test_a_linked_form_is_named_and_not_opened(settings) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return _site({"/": '<a href="/files/form.pdf">Employment application</a>'})(request)

    with count_reads() as reads:
        found = await _ask(settings, handler, FIND, {"company": HOME})
    assert "/files/form.pdf" not in asked and not reads.failed
    assert "/files/form.pdf was not read because documents" in found.data["note"]


async def test_careers_pages_past_the_page_limit_are_named(settings) -> None:
    """X6. The page that names the board is linked, and the search ends before it."""
    names = "abcdefghi"
    pages = {f"/careers/{name}": "" for name in names}
    pages["/"] = "".join(f'<a href="/careers/{name}">Careers {name}</a>' for name in names)
    pages["/careers/h"] = '<a href="https://jobs.ashbyhq.com/bramblewick">Open jobs</a>'
    found = await _ask(settings, _site(pages), FIND, {"company": HOME})
    assert found.data["count"] == 0 and len(found.data["pages_read"]) == 7
    left = f"https://{HOME}/careers/g, https://{HOME}/careers/h, https://{HOME}/careers/i were not"
    assert f"{left} read because the page limit was reached" in found.data["note"]
