from __future__ import annotations

import httpx
from conftest import call_adapter

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.primitives import Dataset
from pergamon.providers.families import FeedAdapter, OAIAdapter
from pergamon.research import RecordCall, _compact


def _feed_adapter(settings: Settings) -> tuple[FeedAdapter, HttpGateway]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"feeds.list must not touch the network: {request.url}")

    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(handler),
        resolve_dns=False,
    )
    return FeedAdapter(settings, http), http


async def test_feeds_list_declares_explicit_primitives(settings) -> None:
    adapter, http = _feed_adapter(settings)
    await http.close()
    assert adapter.primitive_capabilities() >= {"feeds.list", "feed.read"}


async def test_oai_identify_declares_explicit_primitives(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )
    try:
        adapter = OAIAdapter(settings, http)
        assert adapter.primitive_capabilities() >= {
            "repository.identify",
            "records.list",
            "records.get",
        }
    finally:
        await http.close()


async def test_feeds_list_returns_one_typed_record_per_configured_feed(settings) -> None:
    configured = settings.model_copy(
        update={
            "feed_sites": {
                "b-source": "https://feeds.test/b.xml",
                "a-source": "https://feeds.test/a.xml",
            }
        }
    )
    adapter, http = _feed_adapter(configured)
    try:
        result = await call_adapter(adapter, "feeds.list", {})
    finally:
        await http.close()

    assert result.data == {
        "feeds": [
            {"alias": "a-source", "url": "https://feeds.test/a.xml"},
            {"alias": "b-source", "url": "https://feeds.test/b.xml"},
        ]
    }
    assert result.source_urls == []
    records = result.primitives
    assert [record.id for record in records] == ["feeds:a-source", "feeds:b-source"]
    assert all(isinstance(record, Dataset) for record in records)
    first = records[0]
    assert first.title == first.name == "a-source"
    assert first.url == "https://feeds.test/a.xml"
    assert first.identifiers == {"alias": "a-source"}
    assert first.attributes == {"alias": "a-source", "url": "https://feeds.test/a.xml"}
    assert first.distributions[0].url == first.url


async def test_feeds_list_record_is_usable_in_compact(settings) -> None:
    configured = settings.model_copy(
        update={"feed_sites": {"mit-news": "https://news.mit.edu/rss/feed"}}
    )
    adapter, http = _feed_adapter(configured)
    try:
        result = await call_adapter(adapter, "feeds.list", {})
    finally:
        await http.close()

    compact = _compact(
        RecordCall(provider="feeds", capability="feeds.list", options={}),
        result.primitives[0],
    )
    assert compact.id == "feeds:mit-news"
    assert compact.kind == "dataset"
    assert compact.url == "https://news.mit.edu/rss/feed"
    assert compact.identifiers == {"alias": "mit-news"}
    assert compact.detail.capability == "feed.read"
    assert compact.detail.options == {"feed": "mit-news"}


async def test_oai_identify_represents_repository_without_leaking_admin_email(settings) -> None:
    xml = b"""<?xml version="1.0"?>
    <OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">
      <Identify>
        <repositoryName>OAPEN Library</repositoryName>
        <baseURL>https://library.oapen.org/oai/request</baseURL>
        <protocolVersion>2.0</protocolVersion>
        <adminEmail>repository-admin@oapen.example</adminEmail>
        <earliestDatestamp>2011-01-01T00:00:00Z</earliestDatestamp>
        <deletedRecord>no</deletedRecord>
        <granularity>YYYY-MM-DDThh:mm:ssZ</granularity>
      </Identify>
    </OAI-PMH>"""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["verb"] == "Identify"
        return httpx.Response(200, content=xml)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = OAIAdapter(settings, http)
    try:
        result = await call_adapter(adapter, "repository.identify", {"site": "oapen"})
    finally:
        await http.close()

    # Raw upstream payload is preserved untouched, including the admin contact.
    assert result.data["repository"]["adminEmail"] == "repository-admin@oapen.example"
    assert result.data["repository"]["protocolVersion"] == "2.0"

    records = result.primitives
    assert len(records) == 1
    record = records[0]
    assert isinstance(record, Dataset)
    assert record.id == "oai:oapen"
    assert record.title == record.name == "OAPEN Library"
    assert record.url == "https://library.oapen.org/oai/request"
    assert record.identifiers == {"site": "oapen"}
    assert record.attributes["granularity"] == "YYYY-MM-DDThh:mm:ssZ"

    compact = _compact(
        RecordCall(
            provider="oai",
            capability="repository.identify",
            options={"site": "oapen"},
        ),
        record,
    )
    assert compact.id == "oai:oapen"
    assert compact.kind == "dataset"
    assert compact.url == "https://library.oapen.org/oai/request"
    assert "repository-admin@oapen.example" not in compact.model_dump_json()
    assert compact.detail.capability == "records.list"
    assert compact.detail.options == {"site": "oapen"}
    assert compact.facts["protocolVersion"] == "2.0"
