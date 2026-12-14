from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import InvalidOptions
from pergamon.http import HttpGateway
from pergamon.providers.cms import (
    WikidataAdapter,
    WikipediaAdapter,
    WordPressAdapter,
)


async def test_wordpress_posts_search_uses_configured_site(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "blog.a4m.com"
        assert request.url.path == "/wp-json/wp/v2/posts"
        return httpx.Response(
            200,
            json=[{"id": 1, "title": {"rendered": "Hello"}}],
            headers={"x-wp-total": "1", "x-wp-totalpages": "1"},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        WordPressAdapter(settings, http),
        "posts.search",
        {"site": "a4m", "query": "hello", "per_page": 1},
    )
    await http.close()
    assert result.data["posts"][0]["id"] == 1
    assert result.page is not None
    assert result.page.total == 1


async def test_wordpress_rejects_unconfigured_site(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_dns=False,
    )
    with pytest.raises(InvalidOptions):
        await call_adapter(WordPressAdapter(settings, http), "posts.search", {"site": "unknown"})
    await http.close()


async def test_wikipedia_search_uses_language_host(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "en.wikipedia.org"
        return httpx.Response(
            200,
            json={
                "query": {
                    "pages": [{"title": "Ada Lovelace", "extract": "Mathematician"}],
                }
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        WikipediaAdapter(settings, http), "pages.search", {"query": "Ada Lovelace", "limit": 1}
    )
    await http.close()
    assert result.data["pages"][0]["title"] == "Ada Lovelace"


async def test_wikidata_get_returns_entity(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["ids"] == "Q7259"
        return httpx.Response(
            200,
            json={"entities": {"Q7259": {"id": "Q7259", "type": "item"}}},
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(WikidataAdapter(http), "entities.get", {"id": "Q7259"})
    await http.close()
    assert result.data["entity"]["id"] == "Q7259"


async def test_wikidata_sparql_returns_bindings_and_primitives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "query.wikidata.org"
        assert request.url.params["query"].startswith("SELECT")
        assert request.url.params["format"] == "json"
        return httpx.Response(
            200,
            json={
                "head": {"vars": ["item", "itemLabel"]},
                "results": {
                    "bindings": [
                        {
                            "item": {
                                "type": "uri",
                                "value": "http://www.wikidata.org/entity/Q42",
                            },
                            "itemLabel": {"type": "literal", "value": "Douglas Adams"},
                        }
                    ]
                },
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(
        WikidataAdapter(http),
        "sparql.query",
        {"query": "SELECT ?item ?itemLabel WHERE { ?item wdt:P31 wd:Q5 } LIMIT 1"},
    )
    await http.close()
    assert result.data["count"] == 1
    assert result.data["bindings"][0]["itemLabel"]["value"] == "Douglas Adams"
    assert result.primitives[0].title == "http://www.wikidata.org/entity/Q42"
    assert result.primitives[0].attributes["binding"]["itemLabel"]["value"] == "Douglas Adams"
