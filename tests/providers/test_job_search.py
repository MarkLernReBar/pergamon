from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.job_search import EmployersHiring
from pergamon.providers.job_tools import build_adapters

# Every company and ad here is made up.
FIND = "employers.search"


def _dice(*rows: dict[str, Any]) -> httpx.Response:
    data = '1:"$x"\n2:["$","$L1",null,' + json.dumps(
        {"jobList": {"data": list(rows), "meta": {"totalResults": 41}}, "totalPages": 2}
    )
    # The page cuts its data into pieces at any place.
    parts = [json.dumps(data[:90])[1:-1], json.dumps(data[90:] + "]\n")[1:-1]]
    scripts = "".join(f'<script>self.__next_f.push([1,"{part}"])</script>' for part in parts)
    return httpx.Response(
        200, text=f"<html>{scripts}</html>", headers={"content-type": "text/html"}
    )


def _row(company: str, title: str, summary: str, kind: str = "Direct Hire") -> dict[str, Any]:
    return {
        "companyName": company,
        "title": title,
        "summary": summary,
        "employerType": kind,
        "postedDate": "2026-12-01T08:00:00Z",
        "detailsPageUrl": f"https://www.dice.com/job-detail/{title.replace(' ', '-')}",
        "jobLocation": {"displayName": "Dayton, Ohio, USA"},
    }


DICE = _dice(
    _row("Bramblewick Inc", "Security Engineer", "You run our Splunk platform. You write rules."),
    _row("Bramblewick, Inc.", "Senior Security Engineer", "Splunk and Python."),
    _row("Oakmoor Labs", "Security Engineer", "You run our firewalls."),
    _row("Quillfeather", "Data Engineer", "Splunk pipelines."),
    _row("Peakhire", "Security Engineer", "Splunk for our client.", "Recruiter"),
)
CARD = """<div data-new-id="77"><article><h2>Security Engineer</h2>
<span class="JobCard_company__x">Fernhollow Bank</span>
<span class="JobCard_location__x">Dayton, OH, US</span>
<p class="JobCard_snippet__x">Know Splunk well. ... <a>Show more</a></p>
<time datetime="2026-12-09T07:14:25Z">Last updated: 17 days ago</time></article></div>"""
TALENT = httpx.Response(200, text=f"<title>Jobs | Talent.com</title>{CARD}")
HIMALAYAS = httpx.Response(
    200,
    json={
        "totalCount": 1,
        "jobs": [
            {
                "title": "Security Engineer",
                "companyName": "Thistledown",
                "locationRestrictions": ["United States"],
                "pubDate": 1796662135,
                "guid": "https://himalayas.app/companies/thistledown/jobs/security-engineer",
                "description": "<p>We are small.</p><p>Splunk experience is a plus.</p>",
            }
        ],
    },
)


async def _ask(settings, replies: dict[str, httpx.Response], **options: Any):
    asked: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url)
        return replies[request.url.host]

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], FIND, options), asked
    finally:
        await http.close()


ALL = {"www.dice.com": DICE, "www.talent.com": TALENT, "himalayas.app": HIMALAYAS}


async def test_employers_whose_ads_name_the_product(settings) -> None:
    result, asked = await _ask(settings, ALL, role="security engineer", product="Splunk")
    rows = {row["company"]: row for row in result.data["employers"]}
    # Two spellings are one company. Its first ad gives the sentence that names the product.
    assert list(rows) == ["Bramblewick Inc", "Fernhollow Bank", "Thistledown"]
    assert rows["Bramblewick Inc"]["ads"] == 2
    first = rows["Bramblewick Inc"]["jobs"][0]
    assert first["says"] == "You run our Splunk platform." and first["posted"] == "2026-12-01"
    assert rows["Fernhollow Bank"]["jobs"][0]["link"] == "https://www.talent.com/view?id=77"
    assert rows["Thistledown"]["jobs"][0]["location"] == "Remote, United States"
    note = result.data["note"]
    assert "Ads left out: 1 do not show the name Splunk" in note
    assert "1 are for other jobs, 1 are from recruiters." in note
    assert result.data["ads_found"] == {"Dice": 41, "Himalayas": 1}
    assert {url.params.get("q") or url.params.get("k") for url in asked} == {
        "Splunk security engineer"
    }


async def test_a_place_leaves_out_the_remote_site(settings) -> None:
    result, asked = await _ask(settings, ALL, role="security engineer", location="Dayton, OH")
    assert {url.host for url in asked} == {"www.dice.com", "www.talent.com"}
    assert "another place" not in result.data["note"]


async def test_ads_far_from_the_place_come_last_and_are_counted(settings) -> None:
    row = _row("Far Works", "Welder", "You weld.")
    far = [row | {"jobLocation": {"displayName": "Toledo, Ohio, USA"}} for _ in range(2)]
    replies = {"www.dice.com": _dice(*far, _row("Near Works", "Welder", "You weld."))}
    for place, first, note in (
        ("Dayton, OH", "Near Works", "another place than Dayton, OH, near or far: 2."),
        ("ohio", "Far Works", ""),
        ("OH", "Far Works", ""),
    ):
        result, _ = await _ask(settings, replies, role="welder", location=place, sites=["dice"])
        assert result.data["employers"][0]["company"] == first
        assert note in result.data["note"] and bool(note) == ("another" in result.data["note"])


async def test_one_site_that_fails_is_named(settings) -> None:
    replies = {**ALL, "www.dice.com": httpx.Response(200, text="<html>New design</html>")}
    result, _ = await _ask(settings, replies, role="security engineer")
    assert "Dice did not answer: The Dice page no longer holds" in result.data["note"]
    assert "Fernhollow Bank" in [row["company"] for row in result.data["employers"]]


async def test_a_foreign_reply_is_no_empty_list(settings) -> None:
    replies = {"www.talent.com": httpx.Response(200, text="<html>Hello</html>")}
    with pytest.raises(UpstreamError, match="no longer holds"):
        await _ask(settings, replies, role="welder", sites=["talent"])


def test_a_search_needs_words() -> None:
    with pytest.raises(ValidationError, match="Give role, product or both"):
        EmployersHiring(location="Ohio")


async def test_no_ads_is_told_from_a_new_design(settings) -> None:
    empty = "<title>Welder Jobs | Talent.com</title><p>No results for welder in Ohio.</p>"
    reply = {"www.talent.com": httpx.Response(200, text=empty)}
    result, _ = await _ask(settings, reply, role="welder", sites=["talent"])
    assert result.data["employers"] == []
    new = {"www.talent.com": httpx.Response(200, text="<title>Talent.com</title><ul></ul>")}
    with pytest.raises(UpstreamError, match="no longer holds"):
        await _ask(settings, new, role="welder", sites=["talent"])
