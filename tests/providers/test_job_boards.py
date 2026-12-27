from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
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
