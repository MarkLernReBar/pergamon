from __future__ import annotations

import httpx

from pergamon.http import HttpGateway
from pergamon.providers.scholarly import (
    ArxivAdapter,
    ArxivSearchOptions,
    EuropePMCAdapter,
    EuropePMCSearchOptions,
    PubMedAdapter,
    PubMedGetOptions,
    PubMedSearchOptions,
)


async def test_pubmed_search_hydrates_summaries(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("esearch.fcgi"):
            assert request.url.params["term"] == "asthma"
            return httpx.Response(
                200,
                json={"esearchresult": {"count": "1", "idlist": ["12345"]}},
            )
        assert request.url.path.endswith("esummary.fcgi")
        assert request.url.params["id"] == "12345"
        return httpx.Response(200, json={"result": {"12345": {"title": "Asthma study"}}})

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await PubMedAdapter(http).execute(
        "articles.search",
        PubMedSearchOptions(query="asthma", limit=1),
        request_id="test",
    )
    await http.close()

    assert result.data["ids"] == ["12345"]
    assert result.data["summaries"][0]["title"] == "Asthma study"


async def test_pubmed_get_fetches_summary_and_abstract(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("esummary.fcgi"):
            return httpx.Response(200, json={"result": {"12345": {"title": "Asthma"}}})
        return httpx.Response(200, text="BACKGROUND: Asthma abstract")

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await PubMedAdapter(http).execute(
        "articles.get",
        PubMedGetOptions(pmid="12345"),
        request_id="test",
    )
    await http.close()

    assert result.data["summary"]["title"] == "Asthma"
    assert "Asthma abstract" in result.data["abstract"]


async def test_europepmc_search_uses_core_records(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["resultType"] == "core"
        return httpx.Response(
            200,
            json={
                "hitCount": 1,
                "nextCursorMark": "next",
                "resultList": {"result": [{"id": "123", "title": "Paper"}]},
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await EuropePMCAdapter(http).execute(
        "articles.search",
        EuropePMCSearchOptions(query="asthma", limit=1),
        request_id="test",
    )
    await http.close()

    assert result.data["records"][0]["id"] == "123"
    assert result.page is not None
    assert result.page.next_cursor == "next"


async def test_arxiv_parses_atom_entries(settings) -> None:
    atom = b"""<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom"
          xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/"
          xmlns:arxiv="http://arxiv.org/schemas/atom">
      <opensearch:totalResults>1</opensearch:totalResults>
      <entry>
        <id>http://arxiv.org/abs/2401.00001v1</id>
        <title>A Useful Paper</title>
        <summary>An abstract.</summary>
        <published>2024-01-01T00:00:00Z</published>
        <updated>2024-01-02T00:00:00Z</updated>
        <author><name>Ada Lovelace</name></author>
        <link href="http://arxiv.org/abs/2401.00001v1" rel="alternate" type="text/html"/>
        <category term="cs.AI"/>
        <arxiv:primary_category term="cs.AI"/>
        <arxiv:doi>10.48550/arXiv.2401.00001</arxiv:doi>
      </entry>
    </feed>"""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["search_query"] == "all:electron"
        return httpx.Response(200, content=atom)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await ArxivAdapter(http).execute(
        "papers.search",
        ArxivSearchOptions(query="all:electron", limit=1),
        request_id="test",
    )
    await http.close()

    entry = result.data["entries"][0]
    assert entry["title"] == "A Useful Paper"
    assert entry["authors"] == ["Ada Lovelace"]
    assert entry["primary_category"] == "cs.AI"
    assert entry["doi"] == "10.48550/arXiv.2401.00001"
