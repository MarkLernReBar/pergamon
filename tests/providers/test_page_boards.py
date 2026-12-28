from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, count_reads
from pergamon.providers import company_sites
from pergamon.providers.job_tools import _read_address, build_adapters

# Every company, code and ad here is made up.
Handler = Callable[[httpx.Request], httpx.Response]
CODE = "0123456789ABCDEF0123456789ABCDEF"
SPLUNK = "<ul><li>Monitor alerts in our Splunk platform.</li></ul>"


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


async def _ask(settings, handler: Handler, capability: str, **options: Any):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


def _html(body: str) -> httpx.Response:
    words = "Bramblewick builds and repairs small boats for harbours along the coast. " * 12
    text = f"<html><head><title>Bramblewick</title></head><body><p>{words}</p>{body}</body></html>"
    return httpx.Response(200, text=text, headers={"content-type": "text/html"})


def _posting(**more: Any) -> str:
    ad = {
        "@type": "JobPosting",
        "title": "Analyst",
        "description": SPLUNK,
        "datePosted": "2026-12-01",
        "hiringOrganization": {"name": "Bramblewick"},
        "jobLocation": {"address": {"addressLocality": "Dayton", "addressRegion": "OH"}},
        **more,
    }
    return f'<script type="application/ld+json">{json.dumps(ad)}</script>'


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("https://bramblewick.na.teamtailor.com/jobs", ("teamtailor", "bramblewick.na")),
        ("https://bramblewick.applytojob.com/apply/AbCdEf1234/Welder", ("jazzhr", "bramblewick")),
        ("https://bramblewick.careerplug.com/jobs/12/apps/new", ("careerplug", "bramblewick")),
        (
            f"https://www.paycomonline.net/v4/ats/web.php/portal/{CODE}/career-page",
            ("paycom", CODE),
        ),
        (f"https://www.paycomonline.net/v4/ats/web.php/jobs?clientkey={CODE}", ("paycom", CODE)),
        (
            "https://bramblewick.avature.net/en_US/careers/JobDetail/Dayton-Welder/12",
            ("avature", "bramblewick.avature.net/careers"),
        ),
    ],
)
def test_an_address_names_the_board(address: str, expected: tuple[str, str]) -> None:
    assert _read_address(address) == expected


@pytest.mark.parametrize(
    "address",
    [
        "https://app.careerplug.com/user/sign_in",
        "https://www.paycomonline.net/",
        "https://bramblewick.avature.net/",
        "https://bramblewick.avature.net/militaryevents",
        "https://bramblewick.avature.net/en_US/TalentCommunity/Register",
    ],
)
def test_a_shared_address_names_no_employer(address: str) -> None:
    with pytest.raises(InvalidOptions):
        _read_address(address)


# SuccessFactors


def _item(title: str, number: str, text: str, guid: str = "x") -> str:
    return (
        f"<item><title><![CDATA[{title}]]></title><description><![CDATA[{text}]]></description>"
        f"<pubDate>Thu, 24 Dec 2026 8:00:00 GMT</pubDate><guid>{guid}</guid>"
        f"<link>https://jobs.bramblewick.example.com/job/{number}/?feedId=null</link></item>"
    )


def _successfactors(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/services/rss/job/":
        words = request.url.params.get("keywords", "")
        item = (
            _item("Analyst (Dayton, Ohio, US, 45402)", "Analyst/11", SPLUNK)
            if words == "(Splunk)"
            else _item("No jobs currently available", "", "Click above", guid="0")
        )
        return httpx.Response(200, text=f"<rss><channel>{item}</channel></rss>")
    if path == "/search/":
        rows = "".join(
            f'<tr class="data-row"><td><a class="jobTitle-link" href="/job/{name}/{number}/">'
            f'{name}</a></td><td class="jobLocation">Dayton, OH</td>'
            '<td class="jobDate">Dec 24, 2026</td></tr>'
            for name, number in (("Analyst", 11), ("Welder", 12))
        )
        return _html(
            f'<span class="paginationLabel">Results <b>1 – 2</b> of <b>1,240</b></span>'
            f'<table id="searchresults">{rows}</table>'
        )
    assert path == "/job/Welder/12/", "An ad that came with its text is not opened"
    return _html(
        '<meta property="og:title" content="Welder"><meta itemprop="datePosted" '
        'content="Thu Dec 24 08:00:00 UTC 2026"><span itemprop="description">You weld.</span>'
    )


async def test_successfactors_searches_the_text_of_the_ads(settings) -> None:
    result = await _ask(
        settings,
        _successfactors,
        "tools.mentioned",
        board="successfactors",
        account="https://jobs.bramblewick.example.com/search/",
        products=["Splunk"],
    )
    (tool,) = result.data["products"]
    assert tool["sentence"] == "Monitor alerts in our Splunk platform."
    assert tool["posted"] == "2026-12-24" and tool["location"] == "Dayton, Ohio, US, 45402"
    assert result.data["ads_open"] == 1240 and result.data["ads_read"] == 2


async def test_successfactors_tiles_give_the_count(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/":
            return _html(
                '<ul id="job-tile-list" aria-rowcount="434"><li class="job-tile"><a '
                'class="jobTitle-link" href="/Plant/job/Welder/12/">Welder</a><div '
                'id="job-12-desktop-section-location-value">Dayton, OH</div></li></ul>'
            )
        return _successfactors(httpx.Request("GET", str(request.url).replace("/Plant", "")))

    result = await _ask(
        settings,
        handler,
        "tools.mentioned",
        board="successfactors",
        account="jobs.bramblewick.example.com",
    )
    assert result.data["ads_open"] == 434


@pytest.mark.parametrize("feed", ["empty", "ads"])
async def test_another_page_in_place_of_successfactors_is_no_empty_board(settings, feed) -> None:
    """X5. A notice that comes with 200 does not show that the company has no open ads."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/":
            return _html("<p>We are working on this site. Please come back later.</p>")
        if feed == "ads" and not request.url.params.get("keywords"):
            item = _item("Welder (Dayton, Ohio, US, 45402)", "Welder/12", "You weld.")
            return httpx.Response(200, text=f"<rss><channel>{item}</channel></rss>")
        return _successfactors(request)

    asked = {"board": "successfactors", "account": "jobs.bramblewick.example.com"}
    with count_reads() as reads:
        if feed == "empty":
            with pytest.raises(UpstreamError, match="did not show its list of ads"):
                await _ask(settings, handler, "tools.mentioned", **asked)
        else:  # The feed proves some ads, and the count of the list is still missing.
            result = await _ask(settings, handler, "tools.mentioned", **asked)
            assert result.data["ads_read"] == 1 and result.data["ads_open"] is None
            assert "Every open ad was read" not in result.data["note"]
            assert reads.failed


async def test_a_successfactors_list_drawn_by_script_can_be_empty(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/":
            return _html('<script src="/platform/js/j2w/min/j2w.core.min.js"></script>')
        return _successfactors(request)

    with count_reads() as reads:
        result = await _ask(
            settings,
            handler,
            "tools.mentioned",
            board="successfactors",
            account="jobs.bramblewick.example.com",
        )
    assert result.data["ads_open"] == 0 and not reads.failed


@pytest.mark.parametrize("page", ["script", "notice", "rows"])
async def test_a_full_successfactors_page_is_not_every_ad(settings, page) -> None:
    """X6. A full page without a count can be the start of a longer list, so the site is searched.
    A feed holds the newest twenty ads, and a page of the list holds twenty-five."""
    feed = "".join(
        _item(f"Welder {n} (Dayton, Ohio, US, 45402)", f"Welder/{n}", "You weld.")
        for n in range(20)
    )
    shown = {
        "script": '<script src="/platform/js/j2w/min/j2w.core.min.js"></script>',
        "notice": "<p>We are working on this site. Please come back later.</p>",
        "rows": '<table id="searchresults">'
        + "".join(
            f'<tr class="data-row"><td><a class="jobTitle-link" href="/job/Welder/12/{n}/">'
            "Welder</a></td></tr>"
            for n in range(25)
        )
        + "</table>",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/":
            return _html(shown[page])
        if request.url.path == "/services/rss/job/" and not request.url.params.get("keywords"):
            return httpx.Response(200, text=f"<rss><channel>{feed}</channel></rss>")
        if request.url.path.startswith("/job/Welder/12/"):
            return _successfactors(httpx.Request("GET", f"https://{HOME}/job/Welder/12/"))
        return _successfactors(request)

    with count_reads() as reads:
        result = await _ask(
            settings,
            handler,
            "tools.mentioned",
            board="successfactors",
            account="jobs.bramblewick.example.com",
            products=["Splunk"],
        )
    assert [row["product"] for row in result.data["products"]] == ["Splunk"]
    assert result.data["ads_open"] is None and result.data["read_every_ad"] is False
    assert "Every open ad was read" not in result.data["note"]
    assert bool(reads.failed) is (page == "notice")


# The smaller boards


def _teamtailor(first: int, last: int) -> httpx.Response:
    items = "".join(
        f"<item><title>Welder</title><link>https://x/jobs/{n}-welder</link>"
        f"<description>{'You use Splunk.' if n == 130 else 'You weld.'}</description></item>"
        for n in range(first, last)
    )
    return httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>")


@pytest.mark.parametrize("kind", ["two_pages", "exact", "endless", "repeats", "fails"])
async def test_a_board_without_a_count_is_read_page_by_page(settings, kind) -> None:
    """X6. A full first page does not show that there is no second one."""

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"]) - 1
        if page and kind == "fails":
            return httpx.Response(500)
        if page and kind == "repeats":
            page = 0
        most = {"two_pages": 140, "exact": 100}.get(kind, 10_000)
        return _teamtailor(page * 100, max(page * 100, min((page + 1) * 100, most)))

    result = await _ask(
        settings, handler, "tools.mentioned", account="bramblewick.teamtailor.com"
    )
    counted = {"two_pages": 140, "exact": 100}.get(kind)
    assert result.data["ads_open"] == counted
    assert ("Every open ad was read" in result.data["note"]) is bool(counted)
    assert result.data["ads_read"] == (
        counted or {"endless": 500, "repeats": 100, "fails": 100}[kind]
    )



async def test_teamtailor_feed_is_read_whole(settings) -> None:
    feed = f"""<rss xmlns:tt="https://teamtailor.com/locations"><channel><item><title>Analyst</title>
      <description>{SPLUNK.replace("<", "&lt;")}</description><link>https://x/jobs/77-analyst</link>
      <pubDate>Thu, 10 Dec 2026 03:30:46 -0500</pubDate><tt:locations><tt:location>
      <tt:city>Dayton</tt:city><tt:country>United States</tt:country></tt:location></tt:locations>
      </item></channel></rss>"""
    result = await _ask(
        settings,
        lambda _: httpx.Response(200, text=feed),
        "tools.mentioned",
        account="bramblewick.teamtailor.com",
        categories=["siem"],
    )
    (tool,) = result.data["products"]
    assert tool["location"] == "Dayton, United States" and tool["posted"] == "2026-12-10"
    assert result.data["read_every_ad"] is True


async def test_jazzhr_reads_ads_with_and_without_a_search_block(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        root = "https://bramblewick.applytojob.com/apply"
        if request.url.path == "/apply":
            return _html(
                "Career Page"
                + "".join(
                    f'<li><h3><a href="{root}/{number}/Analyst">Analyst</a></h3><ul>'
                    "<li>Dayton, OH</li></ul></li>"
                    for number in ("AbCdEf1234", "GhIjKl5678")
                )
            )
        if request.url.path == "/apply/AbCdEf1234":
            return _html(_posting())
        return _html(
            '<div class="job-header"><h2>Analyst</h2><div title="Location">Lima, OH</div></div>'
            f'<div id="job-description">{SPLUNK}</div>'
        )

    result = await _ask(
        settings, handler, "tools.mentioned", account="bramblewick.applytojob.com", mentions=5
    )
    (tool,) = result.data["products"]
    assert tool["ads"] == 2 and result.data["company"] == "Bramblewick"


async def test_an_unknown_jazzhr_name_is_no_empty_board(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.jazzhr.com":
            return _html("For job seekers")
        return httpx.Response(302, headers={"location": "https://www.jazzhr.com/job-seekers"})

    with pytest.raises(ResourceNotFound, match="no public job board named nobody"):
        await _ask(settings, handler, "tools.mentioned", account="nobody", board="jazzhr")


async def test_careerplug_reads_the_escaped_text(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/jobs":
            return _html(
                '<div id="job_table"><a href="/jobs/12"><span class="name">Analyst</span>'
                '<div class="job-location">Location: OH-Dayton</div>'
                '<div class="job-post-date">Post Date: 12-24-26</div></a></div>'
            )
        return _html(_posting(description=SPLUNK.replace("<", "&lt;").replace(">", "&gt;")))

    result = await _ask(settings, handler, "tools.mentioned", account="bramblewick.careerplug.com")
    (tool,) = result.data["products"]
    assert tool["sentence"] == "Monitor alerts in our Splunk platform."


async def test_paycom_uses_the_pass_of_its_public_page(settings) -> None:
    root = "https://portal-applicant-tracking.us-cent.paycomonline.net/"
    config = {"sessionJWT": "open", "libConfig": json.dumps({"atsPortalMantleServiceUrl": root})}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.paycomonline.net":
            return _html(f"<script>var configsFromHost = {json.dumps(config)};</script>")
        assert request.headers["authorization"] == "open"
        if request.method == "POST":
            row = {"jobId": 5, "jobTitle": "Analyst", "locations": "Dayton, OH"}
            return httpx.Response(
                200, json={"jobPostingPreviews": [row], "jobPostingPreviewsCount": 1}
            )
        ad = {"jobId": 5, "jobTitle": "Analyst", "description": "", "qualifications": SPLUNK}
        return httpx.Response(200, json={"jobPosting": ad})

    result = await _ask(settings, handler, "tools.mentioned", account=CODE, board="paycom")
    assert [tool["product"] for tool in result.data["products"]] == ["Splunk"]


async def test_paycom_pass_goes_only_to_paycom(settings) -> None:
    config = {
        "sessionJWT": "open",
        "libConfig": json.dumps({"atsPortalMantleServiceUrl": "https://elsewhere.example.com/"}),
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.paycomonline.net"
        return _html(f"<script>var configsFromHost = {json.dumps(config)};</script>")

    with pytest.raises(UpstreamError, match="no longer says where"):
        await _ask(settings, handler, "tools.mentioned", account=CODE, board="paycom")


# Boards behind the careers site of a large employer


def _sites(pages: dict[str, str | int], asked: list[str]) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        url = f"{request.url.host.removeprefix('www.')}{request.url.path}"
        asked.append(url)
        body = pages.get(url, 404)
        return httpx.Response(body) if isinstance(body, int) else _html(body)

    return handler


HOME = "bramblewick.example.com"
WORKDAY = "https://bramble.wd5.myworkdayjobs.com/en-US/Boats/job/Dayton/Welder_R1000/apply"


async def _find(settings, pages: dict[str, str | int]) -> tuple[Any, list[str]]:
    asked: list[str] = []
    result = await _ask(settings, _sites(pages, asked), "boards.find", company=HOME)
    return [(b["board"], b["account"]) for b in result.data["boards"]], asked


async def test_the_apply_button_of_one_ad_names_the_board(settings) -> None:
    ads = "".join(f'<a href="/en/job/dayton/welder/{n}">Welder</a>' for n in (10001, 10002, 10003))
    boards, asked = await _find(
        settings,
        {
            f"{HOME}/": f'<a href="https://careers.{HOME}/en">Careers</a>',
            f"careers.{HOME}/en": '<a href="/en/search-jobs">Search jobs</a>',
            f"careers.{HOME}/en/search-jobs": ads,
            f"careers.{HOME}/en/job/dayton/welder/10001": f'<div data-apply-url="{WORKDAY}"></div>',
        },
    )
    assert boards == [("workday", "bramble.wd5/Boats")] and len(asked) == 4


async def test_a_list_drawn_by_script_names_the_board_in_its_data(settings) -> None:
    data = json.dumps({"applyUrl": WORKDAY}).replace("/", "\\/")
    boards, _ = await _find(
        settings,
        {
            f"{HOME}/": f'<a href="https://careers.{HOME}/us/en">Careers</a>',
            f"careers.{HOME}/us/en": '<img src="https://cdn.phenompeople.com/x.png">',
            f"careers.{HOME}/us/en/search-results": f"<script>var d = {data}</script>",
        },
    )
    assert boards == [("workday", "bramble.wd5/Boats")]


async def test_a_successfactors_site_is_its_own_board(settings) -> None:
    boards, _ = await _find(
        settings,
        {
            f"{HOME}/": f'<a href="https://jobs.{HOME}/">Careers</a>',
            f"jobs.{HOME}/": '<img src="https://rmkcdn.successfactors.com/1/a.png">',
        },
    )
    assert boards == [("successfactors", f"jobs.{HOME}")]


async def test_a_refused_home_page_is_not_asked_again(settings) -> None:
    host = "https://abcd.fa.us2.oraclecloud.com:443"
    boards, asked = await _find(
        settings,
        {
            f"{HOME}/": 403,
            f"careers.{HOME}/": f'<a href="https://{HOME}/careers">Careers</a>'
            '<a href="/en/sites/CX_7">All jobs</a>',
            f"careers.{HOME}/en/sites/CX_7": f'<script src="{host}/hcmUI/custom.js"></script>',
        },
    )
    assert boards == [("oracle", "abcd.fa.us2/CX_7")]
    assert asked.count(f"{HOME}/") == 1 and f"{HOME}/careers" not in asked


async def test_two_sites_that_send_visitors_to_each_other_end_the_search(settings) -> None:
    asked: list[str] = []
    other = "bramblewick-jobs.example.org"

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host.removeprefix("www.")
        asked.append(f"{host}{request.url.path}")
        if asked[-1] == f"{HOME}/":
            return _html(f'<a href="https://{HOME}/careers">Careers</a>')
        if asked[-1] == f"{HOME}/careers":
            return httpx.Response(302, headers={"location": f"https://{other}/"})
        if asked[-1] == f"{other}/":
            return httpx.Response(302, headers={"location": f"https://{HOME}/careers"})
        return httpx.Response(404)

    result = await _ask(settings, handler, "boards.find", company=HOME)
    assert result.data["boards"] == []
    assert asked.count(f"{HOME}/careers") == 1 and asked.count(f"{other}/") == 1


# Avature


def _avature(host: str, count: str) -> Handler:
    def ad(number: int, title: str) -> str:
        link = f"https://{host}/en_US/careers/JobDetail/Dayton-{title}/{number}"
        return (
            f'<article class="article--result"><h3 class="article__title"><a href="{link}">{title}'
            f'</a></h3><span class="list-item-location">Dayton, Ohio</span><a href="{link}">Apply'
            "</a></article>"
        )

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/careers/")
        assert request.url.host == host
        if path == "SearchJobs/":
            return _html(
                f'{count}{ad(11, "Welder")}<a href="?jobRecordsPerPage=6&jobOffset=6">Next</a>'
            )
        if path == "SearchJobs/Splunk/feed/":
            link = f"https://{host}/careers/JobDetail/Dayton-Analyst/12"
            return httpx.Response(
                200,
                text="<rss><channel><item><title><![CDATA[Risk &amp; Analyst]]></title>"
                "<description><![CDATA[Dayton Ohio - 77]]></description>"
                f"<link>{link}</link><pubDate>Tue, 08 Dec 2026 00:00:00 +0000"
                "</pubDate></item></channel></rss>",
            )
        if path == "SearchJobs/Workday/feed/":
            return httpx.Response(200, text="<rss><channel></channel></rss>")
        number = path.removeprefix("JobDetail/")
        if number == "11":  # The ad closed after it was listed.
            return httpx.Response(302, headers={"location": f"https://{host}/en_US/careers/Error"})
        if path.endswith("Error"):
            return httpx.Response(403, text="<html>Not here</html>")
        assert number == "12"
        return _html(
            '<meta property="og:title" content="Risk &amp;amp; Analyst">'
            "<main><aside>Apply with Workday</aside>"
            '<div class="article__content__view__field__label">Company</div>'
            f'<div class="article__content__view__field__value">Bramblewick</div>{SPLUNK}</main>'
        )

    return answer


@pytest.mark.parametrize(
    ("count", "total"), [('<div aria-label="1,275 results">1-6</div>', 1275), ("", None)]
)
async def test_avature_searches_for_the_ads_its_first_page_leaves_out(
    settings, count, total
) -> None:
    result = await _ask(
        settings,
        _avature("bramblewick.avature.net", count),
        "tools.mentioned",
        account="https://bramblewick.avature.net/en_US/careers/SearchJobs",
        products=["Splunk", "Workday"],
    )
    assert result.data["ads_open"] == total
    assert [row["product"] for row in result.data["products"]] == ["Splunk"]
    assert result.data["products"][0]["job_title"] == "Risk & Analyst"
    assert result.data["company"] == "Bramblewick"
    assert result.data["ads_read"] == 1


async def test_avature_stands_at_the_companys_own_address(settings) -> None:
    portal = (
        '<meta name="avature.portal.id" content="4"/>'
        '<meta name="avature.portal.urlPath" content="careers"/>'
    )

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host in ("bramblewick.example.com", "www.bramblewick.example.com"):
            return _html('<a href="https://jobs.bramblewick.example.com/en_US/careers">Careers</a>')
        return _html(portal)

    found = await _ask(settings, answer, "boards.find", company="bramblewick.example.com")
    board = found.data["boards"][0]
    assert (board["board"], board["account"]) == (
        "avature",
        "jobs.bramblewick.example.com/careers",
    )


async def test_a_page_without_an_avature_list_is_an_error(settings) -> None:
    with pytest.raises(UpstreamError):
        await _ask(
            settings,
            lambda _: _html("<p>Down for maintenance</p>"),
            "tools.mentioned",
            account="bramblewick.avature.net/careers",
            products=["Splunk"],
        )
