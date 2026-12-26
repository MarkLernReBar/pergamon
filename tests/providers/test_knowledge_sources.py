from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter

from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.knowledge_sources import (
    DOAJAdapter,
    DOAJArticlesSearchOptions,
    HALAdapter,
    NTRSAdapter,
    OpenAlexAdapter,
    OpenAlexWorkOptions,
    OpenReviewAdapter,
    build_adapters,
)


def _http(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_build_adapters_exposes_the_five_providers() -> None:
    http = HttpGateway(Settings(env="development"), resolve_dns=False)
    adapters = build_adapters(http)
    await http.close()

    assert {adapter.provider_id for adapter in adapters} == {
        "doaj",
        "hal",
        "nasa-ntrs",
        "openalex",
        "openreview",
    }
    for adapter in adapters:
        assert adapter.primitive_capabilities() == {
            capability.id for capability in adapter.descriptor.capabilities
        }


async def test_openalex_search_maps_records_primitives_and_next_page(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.openalex.org"
        assert request.url.path == "/works"
        assert request.url.params["search"] == "lunar regolith"
        assert request.url.params["per-page"] == "2"
        assert request.url.params["page"] == "1"
        return httpx.Response(
            200,
            json={
                "meta": {"count": 9, "page": 1, "per_page": 2},
                "results": [
                    {
                        "id": "https://openalex.org/W1",
                        "doi": "https://doi.org/10.1000/one",
                        "display_name": "Lunar regolith",
                        "publication_year": 2023,
                        "publication_date": "2023-05-01",
                        "type": "article",
                        "cited_by_count": 4,
                        "open_access": {"oa_status": "gold"},
                        "primary_location": {
                            "landing_page_url": "https://example.org/one",
                            "source": {"display_name": "Icarus"},
                        },
                        "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
                    }
                ],
            },
        )

    http = _http(settings, handler)
    result = await call_adapter(
        OpenAlexAdapter(http), "works.search", {"query": "lunar regolith", "limit": 2}
    )
    await http.close()

    record = result.data["items"][0]
    assert record["id"] == "W1"
    assert record["doi"] == "10.1000/one"
    assert record["venue"] == "Icarus"
    assert record["authors"] == ["Ada Lovelace"]
    assert result.page is not None
    assert result.page.total == 9
    assert result.page.next_cursor == "2"
    assert result.source_urls[0].startswith("https://api.openalex.org/works?")
    primitive = result.primitives[0]
    assert primitive.id == "openalex:W1"
    assert primitive.identifiers["doi"] == "10.1000/one"


async def test_openalex_get_normalizes_doi_and_maps_missing(settings) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if "W404" in request.url.path:
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(
            200,
            json={"id": "https://openalex.org/W2", "display_name": "A work", "type": "article"},
        )

    http = _http(settings, handler)
    adapter = OpenAlexAdapter(http)
    result = await call_adapter(adapter, "works.get", {"id": "10.1000/two"})
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "works.get", {"id": "W404"})
    await http.close()

    assert seen[0] == "/works/doi:10.1000/two"
    assert result.data["work"]["id"] == "W2"


async def test_ntrs_search_posts_paging_body_and_keeps_numeric_ids(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.host == "ntrs.nasa.gov"
        assert request.url.path == "/api/citations/search"
        body = request.read().decode()
        payload = json.loads(body)
        assert payload == {"q": "lunar regolith", "page": {"size": 2, "from": 2}}
        return httpx.Response(
            200,
            json={
                "stats": {"total": 5},
                "results": [
                    {
                        "id": 20230014843,
                        "title": "RF Metrology",
                        "stiType": "PRESENTATION",
                        "distributionDate": "2023-10-31T04:00:00.0000000+00:00",
                        "keywords": ["regolith"],
                        "abstract": "Presentation abstract",
                        "authorAffiliations": [{"meta": {"author": {"name": "Kerry Johnson"}}}],
                    }
                ],
            },
        )

    http = _http(settings, handler)
    result = await call_adapter(
        NTRSAdapter(http), "citations.search", {"query": "lunar regolith", "limit": 2, "page": 2}
    )
    await http.close()

    record = result.data["items"][0]
    assert record["id"] == "20230014843"
    assert record["url"] == "https://ntrs.nasa.gov/citations/20230014843"
    assert record["authors"] == ["Kerry Johnson"]
    assert result.primitives[0].id == "nasa-ntrs:20230014843"
    assert result.primitives[0].published_at is not None
    assert result.page is not None and result.page.total == 5


async def test_ntrs_get_maps_missing_citation(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"statusCode": 404})

    http = _http(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(NTRSAdapter(http), "citations.get", {"id": "99999999999"})
    await http.close()


async def test_doaj_search_quotes_query_and_maps_bibjson(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "doaj.org"
        assert (
            request.url.raw_path
            == b"/api/v4/search/articles/graph%20neural%20networks?pageSize=2&page=3"
        )
        assert request.url.params["pageSize"] == "2"
        assert request.url.params["page"] == "3"
        return httpx.Response(
            200,
            json={
                "total": 7,
                "page": 3,
                "pageSize": 2,
                "results": [
                    {
                        "id": "a" * 32,
                        "bibjson": {
                            "title": "Open access article",
                            "year": 2024,
                            "abstract": "Abstract text",
                            "author": [{"name": "Grace Hopper"}],
                            "journal": {"title": "Journal of Examples"},
                            "identifier": [{"id": "10.1000/three", "type": "doi"}],
                        },
                    }
                ],
            },
        )

    http = _http(settings, handler)
    result = await call_adapter(
        DOAJAdapter(http),
        "articles.search",
        {"query": "graph neural networks", "limit": 2, "page": 3},
    )
    await http.close()

    record = result.data["items"][0]
    assert record["doi"] == "10.1000/three"
    assert record["journal"] == "Journal of Examples"
    assert record["url"] == f"https://doaj.org/article/{'a' * 32}"
    assert result.page is not None and result.page.next_cursor == "4"
    assert result.primitives[0].venue == "Journal of Examples"


async def test_doaj_article_get_rejects_bad_id_and_maps_missing(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not found"})

    http = _http(settings, handler)
    adapter = DOAJAdapter(http)
    with pytest.raises(ValueError):
        await call_adapter(adapter, "articles.get", {"id": "not-an-id"})
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "articles.get", {"id": "b" * 32})
    await http.close()


async def test_hal_search_uses_solr_fields_and_reports_paging(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.archives-ouvertes.fr"
        assert request.url.path == "/search/"
        assert request.url.params["q"] == "graph neural networks"
        assert request.url.params["rows"] == "2"
        assert request.url.params["start"] == "2"
        assert "docid" in request.url.params["fl"]
        assert request.url.params["sort"] == "producedDateY_i desc"
        return httpx.Response(
            200,
            json={
                "response": {
                    "numFound": 6,
                    "start": 2,
                    "docs": [
                        {
                            "docid": "4642650",
                            "title_s": ["A HAL paper"],
                            "authFullName_s": ["Benyamin Ghojogh"],
                            "uri_s": "https://hal.science/hal-04642650v1",
                            "producedDateY_i": 2024,
                            "docType_s": "UNDEFINED",
                            "language_s": ["en"],
                        }
                    ],
                }
            },
        )

    http = _http(settings, handler)
    result = await call_adapter(
        HALAdapter(http),
        "publications.search",
        {
            "query": "graph neural networks",
            "limit": 2,
            "page": 2,
            "sort": "producedDateY_i desc",
        },
    )
    await http.close()

    record = result.data["items"][0]
    assert record["id"] == "4642650"
    assert record["url"] == "https://hal.science/hal-04642650v1"
    assert result.primitives[0].id == "hal:4642650"
    assert result.page is not None and result.page.total == 6


async def test_hal_get_maps_empty_result_to_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["q"] == "docid:999999999"
        return httpx.Response(200, json={"response": {"numFound": 0, "docs": []}})

    http = _http(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(HALAdapter(http), "publications.get", {"id": "999999999"})
    await http.close()


async def test_openreview_search_maps_note_values_and_offset(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api2.openreview.net"
        assert request.url.path == "/notes/search"
        assert request.url.params["term"] == "lunar regolith"
        assert request.url.params["source"] == "forum"
        assert request.url.params["limit"] == "2"
        assert request.url.params["offset"] == "2"
        return httpx.Response(
            200,
            json={
                "count": 9,
                "notes": [
                    {
                        "id": "note1",
                        "forum": "forum1",
                        "pdate": 1609459200000,
                        "license": "CC BY-SA 4.0",
                        "content": {
                            "title": {"value": "A note"},
                            "authors": {"value": ["Hanjie Song"]},
                            "venue": {"value": "Remote Sensing 2021"},
                            "abstract": {"value": "Abstract"},
                        },
                    }
                ],
            },
        )

    http = _http(settings, handler)
    result = await call_adapter(
        OpenReviewAdapter(http),
        "notes.search",
        {"term": "lunar regolith", "limit": 2, "page": 2},
    )
    await http.close()

    record = result.data["items"][0]
    assert record["title"] == "A note"
    assert record["authors"] == ["Hanjie Song"]
    assert record["url"] == "https://openreview.net/forum?id=forum1"
    assert result.primitives[0].id == "openreview:note1"
    assert result.page is not None and result.page.next_cursor == "3"


async def test_openreview_venue_get_maps_group_and_missing(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["id"] == "missing":
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(
            200,
            json={"groups": [{"id": "ICLR.cc", "cdate": 1531166049490, "members": ["~A1"]}]},
        )

    http = _http(settings, handler)
    adapter = OpenReviewAdapter(http)
    result = await call_adapter(adapter, "venues.get", {"id": "ICLR.cc"})
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "venues.get", {"id": "missing"})
    await http.close()

    assert result.data["venue"]["id"] == "ICLR.cc"
    assert result.primitives[0].kind == "organization"


async def test_search_options_reject_out_of_range_and_extra_fields(settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapter = OpenAlexAdapter(http)
    with pytest.raises(ValueError):
        OpenAlexWorkOptions(id="not-a-work")
    with pytest.raises(ValueError):
        DOAJArticlesSearchOptions(query="x", limit=0)
    with pytest.raises(ValueError):
        await call_adapter(adapter, "works.search", {"query": "x", "page": 0})
    with pytest.raises(ValueError):
        await call_adapter(adapter, "works.search", {"query": "x", "unexpected": 1})
    await http.close()


@pytest.mark.parametrize(
    ("adapter_type", "capability", "options", "wrap"),
    [
        (OpenAlexAdapter, "works.search", {"query": "a"}, lambda rows: {"results": rows}),
        (NTRSAdapter, "citations.search", {"query": "a"}, lambda rows: {"results": rows}),
        (DOAJAdapter, "articles.search", {"query": "a"}, lambda rows: {"results": rows}),
        (
            HALAdapter,
            "publications.search",
            {"query": "a"},
            lambda rows: {"response": {"docs": rows}},
        ),
        (OpenReviewAdapter, "notes.search", {"term": "a"}, lambda rows: {"notes": rows}),
    ],
)
async def test_changed_rows_raise_and_an_empty_list_stays_empty(
    settings, adapter_type, capability, options, wrap
) -> None:
    http = _http(settings, lambda request: httpx.Response(200, json=wrap([{"name": "A"}])))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(adapter_type(http), capability, options)
    await http.close()
    http = _http(settings, lambda request: httpx.Response(200, json=wrap([])))
    result = await call_adapter(adapter_type(http), capability, options)
    await http.close()
    assert result.data["count"] == 0


@pytest.mark.parametrize(
    ("adapter_type", "capability", "record_id"),
    [
        (OpenAlexAdapter, "works.get", "W12345"),
        (NTRSAdapter, "citations.get", "1"),
        (DOAJAdapter, "articles.get", "0" * 32),
    ],
)
async def test_a_blank_record_raises(settings, adapter_type, capability, record_id) -> None:
    http = _http(settings, lambda request: httpx.Response(200, json={"message": "busy"}))
    with pytest.raises(UpstreamError, match="could not be read"):
        await call_adapter(adapter_type(http), capability, {"id": record_id})
    await http.close()
