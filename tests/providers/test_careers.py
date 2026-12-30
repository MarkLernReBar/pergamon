import httpx
import pytest
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.careers import CareerOptions, CareerPages, CareerUrlOptions

HEAD = "<title>My Guy HVAC, Inc., Chicago IL 60646</title>6134 N Milwaukee Ave"
OPEN = "<p>Currently open positions</p><h3>Senior Installer</h3>"
LINK = '<a href="/employment/application/?p=Senior+Installer">Apply</a>'


async def capture(settings, html):
    calls = []

    def fetch(request):
        calls.append(str(request.url))
        return httpx.Response(200, text=html)

    gateway = HttpGateway(settings, transport=httpx.MockTransport(fetch), resolve_dns=False)
    try:
        result = await CareerPages(gateway).execute(
            "jobs.list", CareerOptions(employer="my-guy-hvac"), request_id="test"
        )
        assert calls == ["https://www.myguyhvac.com/employment/"]
        return result
    finally:
        await gateway.close()


async def test_only_employer_published_job_metadata(settings):
    result = await capture(settings, HEAD + OPEN + LINK + LINK)
    (job,) = result.primitives
    assert job.title == "Senior Installer" and job.posted_at is None
    assert job.url.endswith("application/?p=Senior+Installer")
    assert job.organization == result.attribution
    empty = await capture(settings, HEAD + "No current openings")
    assert empty.primitives == [] and "no open roles" in empty.data["limitations"]


@pytest.mark.parametrize(
    "html",
    [
        HEAD + OPEN + LINK.replace('href="/', 'href="https://unrelated.invalid/'),
        HEAD + OPEN + LINK.replace("Senior+Installer", "Different"),
        HEAD + OPEN + "No current openings" + LINK,
        HEAD + "Invalid response",
        OPEN + LINK,
    ],
)
async def test_layout_drift_or_wrong_identity_is_not_an_empty_board(settings, html):
    with pytest.raises(UpstreamError):
        await capture(settings, html)


def test_preset_options_validate_aliases_and_url_options_accept_public_pages():
    with pytest.raises(ValidationError):
        CareerOptions(employer="https://unrelated.invalid/")
    assert CareerUrlOptions(url="https://acme.example/careers").url == "https://acme.example/careers"
    with pytest.raises(ValidationError):
        CareerUrlOptions(url="https://localhost/careers")


async def test_jobs_from_url_reads_json_ld_and_links_from_any_employer(settings):
    html = (
        "<html><head><title>Acme Mechanical Careers</title>"
        '<script type="application/ld+json">'
        '{"@type":"JobPosting","title":"Lead HVAC Technician",'
        '"url":"/careers/lead-hvac","hiringOrganization":{"name":"Acme Mechanical"},'
        '"datePosted":"2026-12-01","employmentType":"FULL_TIME"}'
        "</script></head><body><h1>Join Us</h1></body></html>"
    )

    def fetch(request):
        return httpx.Response(200, text=html)

    gateway = HttpGateway(settings, transport=httpx.MockTransport(fetch), resolve_dns=False)
    try:
        result = await CareerPages(gateway).execute(
            "jobs.from_url",
            CareerUrlOptions(url="https://acme-mech.example/careers"),
            request_id="test",
        )
        assert result.data["count"] == 1
        assert result.primitives[0].title == "Lead HVAC Technician"
        assert result.primitives[0].url == "https://acme-mech.example/careers/lead-hvac"
        assert result.primitives[0].organization == "Acme Mechanical"
    finally:
        await gateway.close()


@pytest.mark.parametrize("problem", ["missing", "external", "notice", "wrong_address", None])
async def test_article_titles_require_their_own_same_origin_apply_link(settings, problem):
    title = "Maintenance"
    head = "D's Air &amp; Heating, Inc. 549 N Monticello Ave Chicago IL 60624 Open Positions"
    if problem == "wrong_address":
        head = head.replace("549", "12")
    if problem == "notice":
        head += " No current openings"
    link = '<a href="/contact">Apply Now</a>'
    second = "" if problem == "missing" else link
    if problem == "external":
        second = link.replace("/contact", "https://other.invalid/contact")
    page = (
        head
        + "<li>Unverified vacancy</li><article><h3>Front office</h3>"
        + link
        + "</article><article><h3>"
        + title
        + "</h3>"
        + second
        + "</article>"
    )
    seen = []

    def fetch(request):
        seen.append((request.method, str(request.url)))
        return httpx.Response(200, text=page)

    gateway = HttpGateway(settings, transport=httpx.MockTransport(fetch), resolve_dns=False)
    try:
        jobs = CareerPages(gateway).execute(
            "jobs.list", CareerOptions(employer="ds-air-heating"), request_id="check"
        )
        if problem:
            with pytest.raises(UpstreamError):
                await jobs
        else:
            result = await jobs
            assert [p.title for p in result.primitives] == ["Front office", title]
            assert len({p.id for p in result.primitives}) == 2
            assert all(p.url == "https://dsairhvac.com/careers" for p in result.primitives)
    finally:
        await gateway.close()
    assert seen == [("GET", "https://dsairhvac.com/careers")]


@pytest.mark.parametrize(
    ("words", "titles", "empty"),
    [
        ("No current job openings", "", True),
        ("No current job openings", "<h3>Installer</h3>", False),
        ("Current job openings", "", False),
    ],
)
async def test_a_branch_page_is_empty_only_when_it_says_so(settings, words, titles, empty):
    page = (
        '<script type="application/ld+json">{"@type": "BreadcrumbList", '
        '"name": "Mr. Duct Heating & Air Conditioning"}</script>'
        "<p>2037 W Belle Plaine Ave. Chicago IL 60618</p><p>Application for employment</p>"
        f"<p>{words}</p><div id='collapsibles'>{titles}</div>"
    )
    gateway = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page)),
        resolve_dns=False,
    )
    try:
        jobs = CareerPages(gateway).execute(
            "jobs.list", CareerOptions(employer="mr-duct"), request_id="check"
        )
        if empty:
            assert (await jobs).primitives == []
        else:
            with pytest.raises(UpstreamError):
                await jobs
    finally:
        await gateway.close()
