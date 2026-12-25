from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.families import ArcGISAdapter, FeedAdapter, OAIAdapter


async def test_feed_reader_parses_rss_and_atom(settings) -> None:
    rss = b'''<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item><guid>1</guid><title>Hello</title><link>https://example.test/1</link>
      <description>Summary</description><pubDate>Fri, 01 Jan 2027 00:00:00 GMT</pubDate></item>
    </channel></rss>'''
    atom = b'''<?xml version="1.0"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <entry><id>tag:1</id><title>Atom</title><link href="https://example.test/atom"/>
      <summary>Atom summary</summary><updated>2027-01-01T00:00:00Z</updated></entry>
    </feed>'''

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=rss if calls == 1 else atom)

    configured = settings.model_copy(
        update={"feed_sites": {"rss": "https://feeds.test/rss", "atom": "https://feeds.test/atom"}}
    )
    http = HttpGateway(configured, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = FeedAdapter(configured, http)
    rss_result = await call_adapter(adapter, "feed.read", {"feed": "rss", "limit": 1})
    atom_result = await call_adapter(adapter, "feed.read", {"feed": "atom", "limit": 1})
    await http.close()
    assert rss_result.data["entries"][0]["title"] == "Hello"
    assert rss_result.primitives[0].kind == "document"
    assert atom_result.data["entries"][0]["title"] == "Atom"


async def test_oai_records_are_limited_and_mapped(settings) -> None:
    xml = b'''<?xml version="1.0"?>
    <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/"
      xmlns:oai_dc="http://www.openarchives.org/OAI/2.0/oai_dc/"
      xmlns:dc="http://purl.org/dc/elements/1.1/">
      <ListRecords>
        <record>
          <header><identifier>oai:test:1</identifier></header>
          <metadata><oai_dc:dc><dc:title>Book</dc:title><dc:creator>Author</dc:creator></oai_dc:dc></metadata>
        </record>
        <resumptionToken>next-token</resumptionToken>
      </ListRecords>
    </OAI-PMH>'''

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["verb"] == "ListRecords"
        return httpx.Response(200, content=xml)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = OAIAdapter(settings, http)
    result = await call_adapter(adapter, "records.list", {"site": "oapen", "limit": 1})
    await http.close()
    assert result.data["records"][0]["title"] == "Book"
    assert result.primitives[0].kind == "document"
    assert result.page is not None
    assert result.page.next_cursor == "next-token"


async def test_arcgis_query_maps_features_and_geometry(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "services.arcgis.com"
        assert request.url.path.endswith("/FeatureServer/0/query")
        return httpx.Response(
            200,
            json={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": 1,
                        "geometry": {"type": "Point", "coordinates": [-105.0, 40.0]},
                        "properties": {"NAME": "Park"},
                    }
                ],
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = ArcGISAdapter(http)
    result = await call_adapter(
        adapter,
        "layers.query",
        {
            "service_url": "https://services.arcgis.com/test/arcgis/rest/services/Parks/FeatureServer",
            "layer_id": 0,
            "limit": 1,
        },
    )
    await http.close()
    assert result.primitives[0].kind == "place"
    assert result.primitives[0].latitude == 40.0


async def _feed(settings, content: str):
    configured = settings.model_copy(update={"feed_sites": {"news": "https://feeds.test/rss"}})
    http = HttpGateway(
        configured,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text=content)),
        resolve_dns=False,
    )
    try:
        return await call_adapter(FeedAdapter(configured, http), "feed.read", {"feed": "news"})
    finally:
        await http.close()


async def test_a_page_that_is_not_a_feed_raises_and_an_empty_feed_stays_empty(settings) -> None:
    for page in (
        "<html><body>Please wait</body></html>",
        "<rss><error/></rss>",
        '<feed xmlns="urn:other"><entry><title>A</title></entry></feed>',
    ):
        with pytest.raises(UpstreamError):
            await _feed(settings, page)
    for page in (
        "<rss><channel><title>News</title></channel></rss>",
        '<feed xmlns="http://www.w3.org/2005/Atom"><title>News</title></feed>',
    ):
        assert (await _feed(settings, page)).data["entries"] == []


async def test_oai_tells_no_records_from_an_unreadable_answer(settings) -> None:
    async def ask(body: str, capability: str = "records.list", **options: str):
        page = f'<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">{body}</OAI-PMH>'
        http = HttpGateway(
            settings,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, text=page)),
            resolve_dns=False,
        )
        try:
            return await call_adapter(
                OAIAdapter(settings, http), capability, {"site": "oapen", **options}
            )
        finally:
            await http.close()

    assert (await ask('<error code="noRecordsMatch"/>')).data["records"] == []
    for body in (
        "<notice/>",
        "<ListRecords><item/></ListRecords>",
        '<error code="badArgument"/>',
    ):
        with pytest.raises(UpstreamError):
            await ask(body)
    with pytest.raises(ResourceNotFound):
        await ask('<error code="idDoesNotExist"/>', "records.get", identifier="oai:a:1")
    with pytest.raises(UpstreamError):
        await ask("<notice/>", "records.get", identifier="oai:a:1")
