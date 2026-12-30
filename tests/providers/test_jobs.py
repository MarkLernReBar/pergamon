from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.jobs import (
    AshbyAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    SmartRecruitersAdapter,
    WorkableAdapter,
    WorkdayAdapter,
)


async def test_greenhouse_list_and_get(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"jobs": [{"id": 1, "title": "Engineer"}]})
        assert request.url.path.endswith("/jobs/1")
        return httpx.Response(200, json={"id": 1, "title": "Engineer"})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = GreenhouseAdapter(http)
    listed = await call_adapter(
        adapter, "jobs.list", {"board_token": "example", "include_content": True}
    )
    job = await call_adapter(adapter, "jobs.get", {"board_token": "example", "job_id": 1})
    await http.close()
    assert listed.data["jobs"][0]["title"] == "Engineer"
    assert job.data["job"]["id"] == 1


async def test_lever_list_uses_site_and_pagination(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["mode"] == "json"
        assert request.url.params["limit"] == "1"
        return httpx.Response(200, json=[{"id": "posting-1", "text": "Engineer"}])

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        LeverAdapter(http), "postings.list", {"site": "example", "limit": 1}
    )
    await http.close()
    assert result.data["postings"][0]["id"] == "posting-1"
    assert result.page is not None
    assert result.page.next_cursor == "1"


async def test_ashby_reads_board(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/job-board/example")
        return httpx.Response(200, json={"jobs": [{"id": "job-1", "title": "Designer"}]})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(AshbyAdapter(http), "board.get", {"board_name": "example"})
    await http.close()
    assert result.data["count"] == 1


async def test_smartrecruiters_reads_postings(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["q"] == "engineer"
        return httpx.Response(
            200,
            json={"content": [{"id": "1", "name": "Engineer"}], "totalFound": 1},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        SmartRecruitersAdapter(http),
        "postings.list",
        {"company": "example", "query": "engineer", "limit": 1},
    )
    await http.close()
    assert result.data["postings"][0]["name"] == "Engineer"


async def test_workable_get_filters_widget_jobs(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["details"] == "true"
        return httpx.Response(
            200,
            json={"jobs": [{"shortcode": "ABC123", "title": "Engineer"}]},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        WorkableAdapter(http), "jobs.get", {"account": "example", "shortcode": "ABC123"}
    )
    await http.close()
    assert result.data["job"]["title"] == "Engineer"


async def test_workday_search_posts_to_tenant_site(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "example.wd1.myworkdayjobs.com"
        body = json.loads(request.content)
        assert body["searchText"] == "engineer"
        return httpx.Response(
            200,
            json={"jobPostings": [{"title": "Engineer"}], "total": 1},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        WorkdayAdapter(http),
        "jobs.search",
        {
            "tenant": "example",
            "wd": 1,
            "site": "careers",
            "search_text": "engineer",
            "limit": 1,
        },
    )
    await http.close()
    assert result.data["jobs"][0]["title"] == "Engineer"


async def test_workday_rejects_unsafe_job_path(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_dns=False,
    )
    with pytest.raises(InvalidOptions):
        await call_adapter(
            WorkdayAdapter(http),
            "jobs.get",
            {"tenant": "example", "wd": 1, "site": "careers", "path": "/etc/passwd"},
        )
    await http.close()


async def test_breezy_list_uses_tenant_json(settings) -> None:
    from pergamon.providers.jobs_extra import BreezyAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "matroid.breezy.hr"
        return httpx.Response(
            200,
            json=[{"id": "job-1", "name": "Engineer", "url": "https://example.test/job"}],
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        BreezyAdapter(http), "jobs.list", {"company": "matroid"}
    )
    await http.close()
    assert result.data["jobs"][0]["name"] == "Engineer"


async def test_pinpoint_get_filters_by_id(settings) -> None:
    from pergamon.providers.jobs_extra import PinpointAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "portnox.pinpointhq.com"
        return httpx.Response(
            200,
            json={"data": [{"id": "1", "title": "SDR", "url": "https://example.test/1"}]},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        PinpointAdapter(http), "jobs.get", {"tenant": "portnox", "id": "1"}
    )
    await http.close()
    assert result.data["job"]["title"] == "SDR"


async def test_bamboohr_list_reads_json_board(settings) -> None:
    from pergamon.providers.jobs_extra import BambooHRAdapter

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "zendesk.bamboohr.com"
        return httpx.Response(
            200,
            json={
                "meta": {"totalCount": 1},
                "result": [{"id": "15", "jobOpeningName": "IT Security Engineer"}],
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        BambooHRAdapter(http), "jobs.list", {"company": "zendesk"}
    )
    await http.close()
    assert result.data["jobs"][0]["jobOpeningName"] == "IT Security Engineer"


async def test_job_lookup_tells_a_changed_board_from_a_missing_job(settings) -> None:
    from pergamon.providers.jobs_extra import PinpointAdapter

    async def look(adapter_type, options, payload):
        http = HttpGateway(
            settings,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
            resolve_dns=False,
        )
        try:
            return await call_adapter(adapter_type(http), "jobs.get", options)
        finally:
            await http.close()

    workable = {"account": "example", "shortcode": "ABC123"}
    with pytest.raises(UpstreamError, match="shortcode"):
        await look(WorkableAdapter, workable, {"jobs": [{"code": "ABC123"}]})
    for jobs in ([], [{"shortcode": "XYZ"}]):
        with pytest.raises(ResourceNotFound):
            await look(WorkableAdapter, workable, {"jobs": jobs})
    pinpoint = {"tenant": "example", "id": "7"}
    with pytest.raises(UpstreamError, match="without an id"):
        await look(PinpointAdapter, pinpoint, {"data": [{"uid": "7"}]})
    with pytest.raises(ResourceNotFound):
        await look(PinpointAdapter, pinpoint, {"data": []})


async def test_bamboohr_tells_a_changed_page_from_a_missing_board(settings) -> None:
    from pergamon.providers.jobs_extra import BambooHRAdapter

    async def ask(handler, capability="jobs.list", **options):
        http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
        try:
            return await call_adapter(
                BambooHRAdapter(http), capability, {"company": "example", **options}
            )
        finally:
            await http.close()

    def page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<html>Please wait</html>")

    def moved(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.bamboohr.com":
            return httpx.Response(302, headers={"location": "https://www.bamboohr.com/"})
        return httpx.Response(200, html="<html>BambooHR</html>")

    with pytest.raises(UpstreamError):
        await ask(page)
    with pytest.raises(ResourceNotFound):
        await ask(moved)
    empty = await ask(
        lambda request: httpx.Response(200, json={"meta": {"totalCount": 0}, "result": []})
    )
    assert empty.data["jobs"] == [] and empty.data["total"] == 0
    with pytest.raises(UpstreamError, match="job opening"):
        await ask(
            lambda request: httpx.Response(200, json={"result": {"opening": {}}}),
            "jobs.get",
            id="1",
        )


async def test_a_board_that_counts_jobs_but_sends_none_raises(settings) -> None:
    async def ask(adapter_type, options, body):
        http = HttpGateway(
            settings,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body)),
            resolve_dns=False,
        )
        try:
            return await call_adapter(adapter_type(http), *options)
        finally:
            await http.close()

    smart = ("postings.list", {"company": "example"})
    workday = ("jobs.search", {"tenant": "example", "wd": 1, "site": "Careers"})
    with pytest.raises(UpstreamError, match="sent none"):
        await ask(SmartRecruitersAdapter, smart, {"content": [], "totalFound": 3})
    with pytest.raises(UpstreamError, match="sent none"):
        await ask(WorkdayAdapter, workday, {"jobPostings": [], "total": 3})
    empty = await ask(SmartRecruitersAdapter, smart, {"content": [], "totalFound": 0})
    assert empty.data["count"] == 0
    empty = await ask(WorkdayAdapter, workday, {"jobPostings": [], "total": 0})
    assert empty.data["count"] == 0


async def test_a_posting_without_its_id_is_an_error(settings) -> None:
    async def ask(adapter_type, options, body):
        http = HttpGateway(
            settings,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body)),
            resolve_dns=False,
        )
        try:
            return await call_adapter(adapter_type(http), *options)
        finally:
            await http.close()

    workday = {"tenant": "example", "wd": 1, "site": "Careers", "path": "/job/Remote/Engineer_1"}
    posting = {"company": "example", "posting_id": "1"}
    cases = [
        (GreenhouseAdapter, ("jobs.get", {"board_token": "example", "job_id": 1}), {"id": 1}),
        (LeverAdapter, ("postings.get", {"site": "example", "posting_id": "a"}), {"id": "a"}),
        (SmartRecruitersAdapter, ("postings.get", posting), {"id": "1"}),
        (WorkdayAdapter, ("jobs.get", workday), {"jobPostingInfo": {"title": "Engineer"}}),
    ]
    for adapter_type, options, record in cases:
        for body in ({}, {"status": "ok"}):
            with pytest.raises(UpstreamError, match="could not be read"):
                await ask(adapter_type, options, body)
        assert record in (await ask(adapter_type, options, record)).data.values()
