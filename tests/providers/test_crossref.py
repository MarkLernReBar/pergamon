from __future__ import annotations

import httpx

from pergamon.http import HttpGateway
from pergamon.providers.crossref import CrossrefAdapter, WorkOptions, WorksSearchOptions


async def test_crossref_work_search_normalizes_items_and_provenance(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.crossref.org"
        assert request.url.path == "/works"
        assert request.url.params["query"] == "retrieval augmented generation"
        assert request.url.params["rows"] == "2"
        return httpx.Response(
            200,
            json={
                "status": "ok",
                "message": {
                    "total-results": 25,
                    "items": [
                        {"DOI": "10.1000/example", "title": ["A paper"]},
                        {"DOI": "10.1000/example-2", "title": ["Another paper"]},
                    ],
                },
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = CrossrefAdapter(http)
    result = await adapter.execute(
        "works.search",
        WorksSearchOptions(query="retrieval augmented generation", limit=2),
        request_id="test",
    )
    await http.close()

    assert result.data["count"] == 2
    assert result.data["total"] == 25
    assert result.page is not None
    assert result.page.next_cursor == "2"
    assert result.source_urls[0].startswith("https://api.crossref.org/works")


async def test_crossref_work_lookup_escapes_doi(settings) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"message": {"DOI": "10.1000/a/b"}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = CrossrefAdapter(http)
    result = await adapter.execute(
        "works.get",
        WorkOptions(doi="https://doi.org/10.1000/a/b"),
        request_id="test",
    )
    await http.close()

    assert seen_paths == ["/works/10.1000%2Fa%2Fb"]
    assert result.data == {"work": {"DOI": "10.1000/a/b"}}


async def test_crossref_invalid_json_is_an_upstream_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = CrossrefAdapter(http)
    try:
        await adapter.execute(
            "works.search",
            WorksSearchOptions(query="x"),
            request_id="test",
        )
    except Exception as exc:
        assert getattr(exc, "code", None) == "upstream_error"
    else:
        raise AssertionError("Expected invalid JSON to fail")
    finally:
        await http.close()
