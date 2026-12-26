from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.hiring_sources import (
    ContractsFinderAdapter,
    JobicyAdapter,
    RemoteOKAdapter,
    TedAdapter,
    WorldBankProcurementAdapter,
    build_adapters,
)


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_build_adapters_ids_are_unique(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapters = build_adapters(http)
    await http.close()
    ids = [adapter.provider_id for adapter in adapters]
    assert ids == ["jobicy", "remoteok", "contracts-finder", "ted", "worldbank-procurement"]
    assert len(set(ids)) == len(ids)
    assert all(adapter.primitive_capabilities() for adapter in adapters)


async def test_jobicy_search_sends_filters_and_maps_jobs(settings) -> None:
    payload = {
        "jobCount": 1,
        "nextCursor": "cursor-token",
        "jobs": [
            {
                "id": 168527,
                "url": "https://jobicy.com/jobs/168527-engineer",
                "jobTitle": "Senior Engineer",
                "companyName": "TRM Labs",
                "jobGeo": "Brazil,  USA",
                "jobType": ["Full-Time"],
                "jobIndustry": ["Software Engineering"],
                "pubDate": "2026-12-11T13:37:01+00:00",
                "expiryDate": "2027-01-10T23:59:59+00:00",
                "jobExcerpt": "Build &amp; ship <b>tools</b>",
                "jobDescription": "<p>Full description</p>",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "jobicy.com"
        assert request.url.params["tag"] == "python"
        assert request.url.params["geo"] == "usa"
        assert request.url.params["count"] == "2"
        assert "industry" not in request.url.params
        return httpx.Response(200, json=payload)

    http = _gateway(settings, handler)
    result = await call_adapter(
        JobicyAdapter(http), "jobs.search", {"tag": "python", "geo": "usa", "count": 2}
    )
    await http.close()

    record = result.data["records"][0]
    assert record["id"] == "jobicy:168527"
    assert record["organization"] == "TRM Labs"
    assert record["labels"] == ["Software Engineering"]
    assert record["summary"] == "Build & ship tools"
    assert result.data["total"] is None
    assert result.data["next_cursor"] == "cursor-token"
    assert result.page is not None and result.page.next_cursor == "cursor-token"
    assert result.primitives[0].kind == "job_posting"
    assert result.primitives[0].id == "jobicy:168527"
    assert result.source_urls[0].startswith("https://jobicy.com/api/v2/remote-jobs?")
    assert "count=2" in result.source_urls[0]


async def test_jobicy_rejects_malformed_job(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jobs": [{"jobTitle": "No id"}]})

    http = _gateway(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(JobicyAdapter(http), "jobs.search", {"tag": "python"})
    await http.close()


async def test_jobicy_rejects_invalid_options(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    model = JobicyAdapter(http).capability("jobs.search").input_model
    await http.close()
    with pytest.raises(ValidationError):
        model.model_validate({"tag": "Python Jobs!", "count": 500})


async def test_remoteok_skips_legal_entry_and_filters_upstream(settings) -> None:
    payload = [
        {"legal": "Link back and credit Remote OK"},
        {
            "id": "1138856",
            "slug": "remote-copywriter",
            "position": "Copywriter",
            "company": "Gravity Global",
            "url": "https://remoteOK.com/remote-jobs/remote-copywriter-1138856",
            "location": "US Only",
            "date": "2026-12-10T21:20:20+00:00",
            "tags": ["marketing", "python"],
            "description": "<div>Write things</div>",
            "salary_min": 0,
            "salary_max": 0,
        },
        {
            "id": "1138857",
            "position": "Engineer",
            "company": "Acme",
            "url": "https://remoteOK.com/remote-jobs/engineer-1138857",
            "date": "2026-12-09T21:20:20+00:00",
            "tags": ["python"],
            "description": "Build things",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "remoteok.com"
        assert request.url.params["tags"] == "python"
        return httpx.Response(200, json=payload)

    http = _gateway(settings, handler)
    result = await call_adapter(RemoteOKAdapter(http), "jobs.search", {"tag": "python", "limit": 1})
    await http.close()

    assert result.data["filter"] == "upstream-tag"
    assert result.data["feed_size"] == 2
    assert result.data["count"] == 1
    assert result.data["legal_notice"] == "Link back and credit Remote OK"
    assert result.data["records"][0]["id"] == "remoteok:1138856"
    assert result.primitives[0].kind == "job_posting"
    assert result.primitives[0].workplace_type == "remote"


async def test_remoteok_without_tag_truncates_locally(settings) -> None:
    payload = [{"id": str(index), "position": f"Job {index}"} for index in range(5)]

    def handler(request: httpx.Request) -> httpx.Response:
        assert "tags" not in request.url.params
        return httpx.Response(200, json=payload)

    http = _gateway(settings, handler)
    result = await call_adapter(RemoteOKAdapter(http), "jobs.search", {"limit": 2})
    await http.close()
    assert result.data["filter"] == "local-limit"
    assert result.data["feed_size"] == 5
    assert [record["id"] for record in result.data["records"]] == ["remoteok:0", "remoteok:1"]


async def test_contracts_finder_posts_keyword_search(settings) -> None:
    payload = {
        "hitCount": 10,
        "maxHits": 20,
        "noticeList": [
            {
                "item": {
                    "noticeIdentifier": "C4N124672639",
                    "title": "Surveying Equipment &amp; Software",
                    "organisationName": "Ferrovial BAM Rail Systems",
                    "publishedDate": "2026-12-04T11:31:11Z",
                    "deadlineDate": "2026-12-18T18:49:00Z",
                    "noticeStatus": "Open",
                    "noticeType": "Contract",
                    "regionText": "Any region",
                    "cpvCodes": "71356100",
                    "valueHigh": 500000,
                    "description": "<p>Survey equipment</p>",
                }
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "www.contractsfinder.service.gov.uk"
        assert request.url.path == "/api/rest/2/search_notices/json"
        body = json.loads(request.content)
        assert body["size"] == 5
        assert body["searchCriteria"] == {
            "types": ["Contract"],
            "keyword": "software",
            "statuses": ["Open"],
        }
        return httpx.Response(200, json=payload)

    http = _gateway(settings, handler)
    result = await call_adapter(
        ContractsFinderAdapter(http),
        "notices.search",
        {"keyword": "software", "status": "Open", "size": 5},
    )
    await http.close()

    record = result.data["records"][0]
    assert record["title"] == "Surveying Equipment & Software"
    assert record["url"] == "https://www.contractsfinder.service.gov.uk/Notice/C4N124672639"
    assert record["deadline"] == "2026-12-18T18:49:00+00:00"
    assert result.data["total"] == 10
    assert result.data["page_limit"] == 20
    assert result.primitives[0].kind == "document"
    assert result.primitives[0].document_type == "Contract"


async def test_contracts_finder_missing_list_is_an_upstream_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"hitCount": 0})

    http = _gateway(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(ContractsFinderAdapter(http), "notices.search", {"keyword": "x-ray"})
    await http.close()


async def test_ted_builds_expert_query_and_prefers_lot_title(settings) -> None:
    payload = {
        "totalNoticeCount": 2675,
        "notices": [
            {
                "publication-number": "831829-2026",
                "title-lot": {"deu": ["Planungsleistungen Heizung"]},
                "title-proc": {"deu": "Planungen"},
                "notice-title": {"hun": "Németország – Építészeti szolgáltatások"},
                "buyer-name": {"deu": ["Gemeinde Steinmauern"]},
                "buyer-country": ["DEU"],
                "publication-date": "2026-12-01+01:00",
                "notice-type": "can-standard",
                "classification-cpv": ["71000000", "71320000", "71000000"],
                "deadline-date-lot": "2026-12-20+01:00",
                "links": {"xml": {"MUL": "https://ted.europa.eu/en/notice/831829-2026/xml"}},
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "api.ted.europa.eu"
        body = json.loads(request.content)
        assert body["query"] == (
            'FT~"software platform"'
            " AND publication-date>=20261201"
            " AND classification-cpv IN (72000000*)"
        )
        assert body["limit"] == 3
        assert body["page"] == 1
        assert "publication-number" in body["fields"]
        return httpx.Response(200, json=payload)

    http = _gateway(settings, handler)
    result = await call_adapter(
        TedAdapter(http),
        "notices.search",
        {
            "keywords": "software platform",
            "published_after": "2026-12-01",
            "cpv": "72000000",
            "limit": 3,
        },
    )
    await http.close()

    record = result.data["records"][0]
    assert record["title"] == "Planungsleistungen Heizung"
    assert record["organization"] == "Gemeinde Steinmauern"
    assert record["url"] == "https://ted.europa.eu/en/notice/831829-2026/xml"
    assert record["published_at"] == "2026-12-01T00:00:00+00:00"
    assert record["deadline"] == "2026-12-20T00:00:00+00:00"
    assert record["cpv_codes"] == ["71000000", "71320000"]
    assert record["location"] == "DEU"
    assert result.data["total"] == 2675
    assert result.page is not None and result.page.next_cursor == "2"
    assert result.primitives[0].published_at is not None


async def test_worldbank_parses_notice_dates_and_offset(settings) -> None:
    payload = {
        "rows": 1,
        "os": "0",
        "total": "19866",
        "procnotices": [
            {
                "id": "OP00486827",
                "notice_type": "Contract Award",
                "noticedate": "10-Dec-2026",
                "project_ctry_name": "Ukraine",
                "project_name": "RISE Program",
                "bid_reference_no": "RISE-C3-MU-CRM",
                "bid_description": "Dynamics 365 Customer Service Professional software",
                "notice_status": "Published",
                "submission_date": "2026-12-10T00:00:00Z",
                "notice_text": "<div><h4>Contract Award</h4></div>",
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "search.worldbank.org"
        assert request.url.params["qterm"] == "software"
        assert request.url.params["rows"] == "1"
        assert request.url.params["format"] == "json"
        return httpx.Response(200, json=payload)

    http = _gateway(settings, handler)
    result = await call_adapter(
        WorldBankProcurementAdapter(http), "notices.search", {"query": "software", "rows": 1}
    )
    await http.close()

    record = result.data["records"][0]
    assert record["id"] == "worldbank-procurement:OP00486827"
    assert record["published_at"] == "2026-12-10T00:00:00+00:00"
    assert record["url"] == (
        "https://projects.worldbank.org/en/projects-operations/procurement-detail/OP00486827"
    )
    assert record["reference"] == "RISE-C3-MU-CRM"
    assert result.data["total"] == 19866
    assert result.data["next_offset"] == 1
    assert result.primitives[0].document_type == "Contract Award"


async def test_worldbank_not_found_is_distinct(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "no"})

    http = _gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            WorldBankProcurementAdapter(http), "notices.search", {"query": "nothing here"}
        )
    await http.close()


async def test_ted_rate_limit_and_portal_errors_surface(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"message": "unavailable"})

    http = _gateway(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(TedAdapter(http), "notices.search", {"keywords": "software"})
    await http.close()


async def test_contracts_finder_rejects_oversized_page(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    model = ContractsFinderAdapter(http).capability("notices.search").input_model
    await http.close()
    with pytest.raises(ValidationError):
        model.model_validate({"keyword": "software", "size": 50})


async def test_remoteok_changed_feed_raises_and_notice_only_is_empty(settings) -> None:
    http = _gateway(
        settings, lambda request: httpx.Response(200, json=[{"jobId": "1", "title": "Engineer"}])
    )
    with pytest.raises(UpstreamError, match="not a posting"):
        await call_adapter(RemoteOKAdapter(http), "jobs.search", {"tag": "python"})
    await http.close()

    http = _gateway(settings, lambda request: httpx.Response(200, json=[{"legal": "Link back"}]))
    result = await call_adapter(RemoteOKAdapter(http), "jobs.search", {"tag": "python"})
    await http.close()
    assert result.data["records"] == []
