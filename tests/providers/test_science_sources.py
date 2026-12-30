from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.science_sources import (
    PLOS_HOSTS,
    BiorxivListOptions,
    OpenCitationsOptions,
    OstiSearchOptions,
    PlosAdapter,
    WhoGhoAdapter,
    build_adapters,
)

OSTI_SEARCH = [
    {
        "osti_id": "1234567",
        "title": "A study of batteries",
        "description": "Battery research summary",
        "authors": ["Doe, Jane"],
        "doi": "10.2172/1234567",
        "journal_name": "Energy Journal",
        "publication_date": "2023-05-01",
        "subjects": ["Batteries"],
        "research_orgs": ["National Lab"],
        "sponsor_orgs": ["DOE"],
        "product_type": "Journal Article",
        "links": [{"rel": "https://www.osti.gov/biblio/1234567"}],
    }
]

REPORTER_SEARCH = {
    "meta": {"total": 1},
    "results": [
        {
            "appl_id": 12345,
            "project_num": "R01CA000001",
            "project_title": "Cancer biology study",
            "abstract_text": "An abstract",
            "organization": {"org_name": "Example University", "org_city": "Seattle"},
            "award_amount": 500000,
            "fiscal_year": 2023,
            "project_start_date": "2023-01-01T00:00:00",
            "project_end_date": "2023-12-31T00:00:00",
            "project_terms": ["cancer"],
            "principal_investigators": [{"full_name": "Jane Doe"}],
        }
    ],
}

BIORXIV_LIST = {
    "messages": [{"status": "ok", "total": 1408}],
    "collection": [
        {
            "doi": "10.1101/2024.01.01.1",
            "title": "A preprint",
            "abstract": "Preprint abstract",
            "authors": "Doe J.; Smith A.",
            "date": "2024-01-02",
            "category": "biochemistry",
            "server": "biorxiv",
            "version": "1",
            "published": "NA",
        }
    ],
}

OPENAIRE_SEARCH = {
    "header": {"numFound": 2},
    "results": [
        {
            "id": "10.20372/openaire/1",
            "mainTitle": "Open access study",
            "description": "Description",
            "authors": [{"fullName": "Jane Doe"}],
            "pids": [{"scheme": "doi", "value": "10.1000/xyz"}],
            "type": "publication",
            "publicationDate": "2022-02-01",
            "publisher": "Example Press",
        }
    ],
}

PLOS_SEARCH = {
    "response": {
        "numFound": 36011,
        "docs": [
            {
                "id": "10.1371/journal.pone.0024441",
                "title": "An article",
                "abstract": "Article abstract",
                "author_display": ["Doe J"],
                "journal": "PLoS ONE",
                "publication_date": "2011-09-06T00:00:00Z",
                "article_type": "Research Article",
                "subject": ["biology"],
            }
        ],
    }
}

OPENCITATIONS = [
    {
        "oci": "06010852256-062201836171",
        "citing": "10.1016/j.tics.2025.04.007",
        "cited": "10.1093/scan/nsm015",
        "creation": "2025-08",
        "timespan": "P18Y2M",
        "journal_sc": "no",
        "author_sc": "no",
    }
]

WHO_INDICATORS = {
    "@odata.context": "metadata",
    "value": [
        {
            "IndicatorCode": "CHOLERA_0000000003",
            "IndicatorName": "Cholera case fatality rate",
            "Language": "EN",
        }
    ],
}

OSF_SEARCH = {
    "data": [
        {
            "id": "bzkfh",
            "attributes": {
                "title": "Safety climate study",
                "description": "A public project",
                "category": "project",
                "date_created": "2021-06-01T12:00:00.000000Z",
                "date_modified": "2022-01-01T12:00:00.000000Z",
                "tags": ["safety"],
                "public": True,
            },
            "links": {"html": "https://osf.io/bzkfh"},
        }
    ]
}


def _gateway(handler) -> HttpGateway:
    return HttpGateway(
        Settings(
            env="development",
            min_host_interval_seconds=0,
            request_timeout_seconds=2,
            default_cache_ttl_seconds=60,
        ),
        transport=httpx.MockTransport(handler),
        resolve_dns=False,
    )


async def _run(handler, provider: str, capability: str, options: dict):
    adapters = build_adapters(_gateway(handler))
    adapter = next(a for a in adapters if a.provider_id == provider)
    return await call_adapter(adapter, capability, options)


@pytest.mark.asyncio
async def test_build_adapters_returns_eight():
    adapters = build_adapters(_gateway(lambda request: httpx.Response(200, json={})))
    assert {a.provider_id for a in adapters} == {
        "osti",
        "nih-reporter",
        "biorxiv",
        "openaire",
        "plos",
        "opencitations",
        "who-gho",
        "osf",
    }


@pytest.mark.asyncio
async def test_osti_search_builds_publications():
    seen: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = request.url
        assert request.headers["Accept"] == "application/json"
        return httpx.Response(200, json=OSTI_SEARCH)

    result = await _run(handler, "osti", "records.search", {"query": "batteries", "limit": 5})
    assert "www.osti.gov" in str(seen["url"].host)
    assert seen["url"].params["q"] == "batteries"
    assert result.data["count"] == 1
    assert len(result.primitives) == result.data["count"]
    record = result.data["records"][0]
    assert record["osti_id"] == "1234567"
    publication = result.primitives[0]
    assert publication.kind == "publication"
    assert publication.doi == "10.2172/1234567"
    assert result.attribution.startswith("U.S. Department of Energy")


@pytest.mark.asyncio
async def test_osti_options_forbid_extra():
    with pytest.raises(ValidationError):
        OstiSearchOptions.model_validate({"query": "x", "bogus": 1})


@pytest.mark.asyncio
async def test_reporter_search_builds_awards():
    seen: dict[str, bytes] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content
        return httpx.Response(200, json=REPORTER_SEARCH)

    result = await _run(handler, "nih-reporter", "projects.search", {"query": "cancer"})
    body = seen["body"].decode()
    import json

    params = json.loads(body)
    assert params["limit"] == 25 and params["offset"] == 0
    assert params["criteria"]["advanced_text_search"]["search_text"] == "cancer"
    assert result.data["count"] == 1
    assert len(result.primitives) == 1
    award = result.primitives[0]
    assert award.title == "Cancer biology study" and award.recipient_name == "Example University"
    assert award.recipient_location == "Seattle"
    assert award.kind == "award"
    assert award.amount == 500000
    assert award.awarding_agency == "NIH"
    assert result.page is not None and result.page.total == 1


@pytest.mark.asyncio
async def test_biorxiv_list_publications():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json=BIORXIV_LIST)

    result = await _run(
        handler,
        "biorxiv",
        "preprints.list",
        {"server": "bioRxiv", "from_date": "2024-01-01", "to_date": "2024-01-15", "count": 5},
    )
    assert "api.biorxiv.org/details/biorxiv/2024-01-01/2024-01-15/0/5" in seen["url"]
    assert result.data["count"] == 1
    assert len(result.primitives) == 1
    publication = result.primitives[0]
    assert publication.doi == "10.1101/2024.01.01.1"
    assert publication.venue == "bioRxiv"


@pytest.mark.asyncio
async def test_biorxiv_rejects_bad_window():
    with pytest.raises(ValidationError):
        BiorxivListOptions.model_validate({"from_date": "2024-05-01", "to_date": "2024-01-01"})
    with pytest.raises(ValidationError):
        BiorxivListOptions.model_validate({"from_date": "2023-01-01", "to_date": "2024-01-03"})


@pytest.mark.asyncio
async def test_biorxiv_error_status_raises():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"messages": [{"status": "Server not recognized"}]})

    with pytest.raises(UpstreamError):
        await _run(
            handler,
            "biorxiv",
            "preprints.list",
            {"from_date": "2024-01-01", "to_date": "2024-01-15"},
        )


@pytest.mark.asyncio
async def test_openaire_search_builds_publications():
    seen: dict[str, httpx.URL] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = request.url
        return httpx.Response(200, json=OPENAIRE_SEARCH)

    result = await _run(handler, "openaire", "research.search", {"query": "covid", "page_size": 5})
    assert seen["url"].params["search"] == "covid"
    assert seen["url"].params["pageSize"] == "5"
    assert result.data["count"] == 1
    publication = result.primitives[0]
    assert publication.doi == "10.1000/xyz"
    assert result.page is not None and result.page.total == 2


@pytest.mark.asyncio
async def test_plos_search_builds_publications():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["q"] = request.url.params["q"]
        seen["fq"] = request.url.params["fq"]
        return httpx.Response(200, json=PLOS_SEARCH)

    result = await _run(
        handler, "plos", "articles.search", {"query": "cells", "journal": "PLoS ONE"}
    )
    assert seen["q"] == "cells"
    assert seen["fq"] == 'journal:"PLoS ONE"'
    assert result.data["count"] == 1
    publication = result.primitives[0]
    assert publication.doi == "10.1371/journal.pone.0024441"
    assert publication.venue == "PLoS ONE"


@pytest.mark.asyncio
async def test_opencitations_builds_citation_entities():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        return httpx.Response(200, json=OPENCITATIONS)

    result = await _run(handler, "opencitations", "citations.list", {"doi": "10.1093/scan/nsm015"})
    assert seen["path"].startswith("/index/coci/api/v1/citations/10.1093")
    assert result.data["count"] == 1
    entity = result.primitives[0]
    assert entity.entity_type == "citation"
    assert entity.identifiers["oci"] == "06010852256-062201836171"


@pytest.mark.asyncio
async def test_opencitations_not_found():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "not found"})

    with pytest.raises(ResourceNotFound):
        await _run(handler, "opencitations", "citations.list", {"doi": "10.5999/none"})


@pytest.mark.asyncio
async def test_opencitations_rejects_bad_doi():
    with pytest.raises(ValidationError):
        OpenCitationsOptions.model_validate({"doi": "not-a-doi"})


@pytest.mark.asyncio
async def test_who_indicator_list():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["filter"] = request.url.params.get("$filter")
        return httpx.Response(200, json=WHO_INDICATORS)

    result = await _run(handler, "who-gho", "indicators.list", {"query": "cholera"})
    assert seen["filter"] == "contains(IndicatorName,'cholera')"
    assert result.data["count"] == 1
    entity = result.primitives[0]
    assert entity.entity_type == "health indicator"
    assert entity.identifiers["indicator_code"] == "CHOLERA_0000000003"


@pytest.mark.asyncio
async def test_who_empty_result():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": []})

    result = await _run(handler, "who-gho", "indicators.list", {"query": "zzzz"})
    assert result.data["count"] == 0
    assert result.primitives == []


@pytest.mark.asyncio
async def test_osf_search_builds_entities():
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["filter"] = request.url.params.get("filter[title]")
        seen["size"] = request.url.params.get("page[size]")
        return httpx.Response(200, json=OSF_SEARCH)

    result = await _run(handler, "osf", "projects.search", {"query": "climate", "limit": 3})
    assert seen["filter"] == "climate"
    assert seen["size"] == "3"
    assert result.data["count"] == 1
    entity = result.primitives[0]
    assert entity.entity_type == "research project"
    assert entity.identifiers.get("osf_id") == "bzkfh"


@pytest.mark.asyncio
async def test_upstream_error_propagates():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    with pytest.raises(UpstreamError):
        await _run(handler, "osf", "projects.search", {"query": "climate"})


@pytest.mark.asyncio
async def test_host_allowlist_enforced():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=PLOS_SEARCH)

    gateway = _gateway(handler)

    class ImpostorPlos(PlosAdapter):
        async def _search(self, options) -> None:  # type: ignore[override]
            await self._http.get("https://evil.example.com/search", allowed_hosts=PLOS_HOSTS)

    adapter = ImpostorPlos(gateway)
    with pytest.raises(Exception, match="allow-listed"):
        await call_adapter(adapter, "articles.search", {"query": "cells"})


@pytest.mark.asyncio
async def test_unsupported_capability_raises():
    adapter = WhoGhoAdapter(_gateway(lambda request: httpx.Response(200, json={})))
    options = adapter.capability("indicators.list").input_model
    with pytest.raises(UpstreamError, match="Unsupported capability"):
        await adapter.execute("bogus.capability", options(), request_id="test")


@pytest.mark.asyncio
async def test_biorxiv_and_plos_empty_collections():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"messages": [{"status": "ok", "total": 0}], "collection": []}
        )

    result = await _run(
        handler, "biorxiv", "preprints.list", {"from_date": "2024-01-01", "to_date": "2024-01-02"}
    )
    assert result.data["count"] == 0
    assert result.primitives == []

    def handler2(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"response": {"numFound": 0, "docs": []}})

    result2 = await _run(handler2, "plos", "articles.search", {"query": "nothing"})
    assert result2.data["count"] == 0
    assert result2.primitives == []


_WINDOW = {"from_date": "2024-01-01", "to_date": "2024-01-02"}
_LISTS = [
    ("osti", "records.search", {"query": "x"}, lambda rows: rows),
    ("nih-reporter", "projects.search", {"query": "x"}, lambda rows: {"results": rows}),
    (
        "biorxiv",
        "preprints.list",
        _WINDOW,
        lambda rows: {"messages": [{"status": "ok"}], "collection": rows},
    ),
    ("openaire", "research.search", {"query": "x"}, lambda rows: {"header": {}, "results": rows}),
    ("plos", "articles.search", {"query": "x"}, lambda rows: {"response": {"docs": rows}}),
    ("opencitations", "citations.list", {"doi": "10.1093/scan/nsm015"}, lambda rows: rows),
    ("who-gho", "indicators.list", {}, lambda rows: {"value": rows}),
    ("osf", "projects.search", {"query": "x"}, lambda rows: {"data": rows}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("provider", "capability", "options", "body"), _LISTS)
async def test_rows_of_another_shape_are_not_an_empty_answer(provider, capability, options, body):
    result = await _run(
        lambda _: httpx.Response(200, json=body([])), provider, capability, options
    )
    assert result.data["count"] == 0 and "note" not in result.data
    with pytest.raises(UpstreamError, match="could be read"):
        changed = body([{"renamed": "1"}, {"renamed": "2"}])
        await _run(lambda _: httpx.Response(200, json=changed), provider, capability, options)


@pytest.mark.asyncio
async def test_rows_that_cannot_be_read_are_counted():
    rows = [*OSTI_SEARCH, {"renamed": "1"}]
    result = await _run(
        lambda _: httpx.Response(200, json=rows), "osti", "records.search", {"query": "x"}
    )
    assert result.data["count"] == 1 and "1 of 2 rows" in result.data["note"]


@pytest.mark.asyncio
async def test_biorxiv_says_when_a_window_has_no_posts():
    body = {"messages": [{"status": "no posts found"}], "collection": []}
    result = await _run(
        lambda _: httpx.Response(200, json=body), "biorxiv", "preprints.list", _WINDOW
    )
    assert result.data["preprints"] == []
