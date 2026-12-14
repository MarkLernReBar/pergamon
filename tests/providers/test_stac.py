from __future__ import annotations

import httpx

from pergamon.http import HttpGateway
from pergamon.providers.stac import StacAdapter, StacCollectionOptions, StacSiteOptions


async def test_stac_lists_and_reads_collections(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "example.org"
        if request.url.path == "/v1/collections":
            assert request.url.params["limit"] == "2"
            return httpx.Response(
                200,
                json={
                    "collections": [
                        {"id": "first", "title": "First collection", "description": "A"},
                        {"id": "second", "title": "Second collection"},
                    ]
                },
            )
        assert request.url.path == "/v1/collections/first"
        return httpx.Response(200, json={"id": "first", "title": "First collection"})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = StacAdapter(http)
    adapter._sites = {"example": "https://example.org/v1"}
    listed = await adapter.execute(
        "collections.list", StacSiteOptions(site="example", limit=2), request_id="test"
    )
    assert listed.data["count"] == 2
    assert listed.primitives[0].kind == "dataset"
    assert listed.primitives[0].identifiers == {"site": "example", "collection": "first"}
    fetched = await adapter.execute(
        "collections.get",
        StacCollectionOptions(site="example", collection_id="first"),
        request_id="test",
    )
    await http.close()
    assert fetched.primitives[0].title == "First collection"
