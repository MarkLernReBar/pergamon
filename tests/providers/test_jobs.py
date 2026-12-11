from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import InvalidOptions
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
