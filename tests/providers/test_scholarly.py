from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter

from pergamon.errors import ResourceNotFound, UpstreamError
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


async def _ask(settings, adapter, capability, options, *replies) -> object:
    left = list(replies)
    http = HttpGateway(
        settings, transport=httpx.MockTransport(lambda _: left.pop(0)), resolve_dns=False
    )
    try:
        return await call_adapter(adapter(http), capability, options)
    finally:
        await http.close()


def _found(*ids: object) -> httpx.Response:
    return httpx.Response(200, json={"esearchresult": {"count": str(len(ids)), "idlist": [*ids]}})


async def test_pubmed_papers_that_cannot_be_read_are_not_left_out_in_silence(settings) -> None:
    search = (settings, PubMedAdapter, "articles.search", {"query": "asthma"})
    empty = await _ask(*search, _found())
    assert empty.data["ids"] == [] and "note" not in empty.data
    with pytest.raises(UpstreamError):
        await _ask(*search, _found({"id": "1"}))
    bare = await _ask(*search, _found("1", "2"), httpx.Response(200, json={"result": {}}))
    assert bare.data["ids"] == ["1", "2"] and bare.data["summaries"] == []
    assert "could not be read" in bare.data["note"]
    part = httpx.Response(200, json={"result": {"1": {"title": "One"}}})
    result = await _ask(*search, _found("1", "2"), part)
    assert len(result.data["summaries"]) == 1 and "1 of 2 rows" in result.data["note"]


async def test_pubmed_says_not_found_only_when_the_answer_lists_its_ids(settings) -> None:
    get = (settings, PubMedAdapter, "articles.get", {"pmid": "1"})
    abstract = httpx.Response(200, text="")
    with pytest.raises(ResourceNotFound):
        await _ask(*get, httpx.Response(200, json={"result": {"uids": []}}), abstract)
    with pytest.raises(UpstreamError) as error:
        await _ask(*get, httpx.Response(200, json={"result": {"records": []}}), abstract)
    assert not isinstance(error.value, ResourceNotFound)


async def test_arxiv_is_empty_only_when_it_counts_none(settings) -> None:
    def feed(total: str) -> httpx.Response:
        return httpx.Response(
            200,
            text='<feed xmlns="http://www.w3.org/2005/Atom" '
            f'xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">{total}</feed>',
        )

    search = (settings, ArxivAdapter, "papers.search", {"query": "all:x"})
    count = "<opensearch:totalResults>{}</opensearch:totalResults>"
    assert (await _ask(*search, feed(count.format(0)))).data["entries"] == []
    for reply in (feed(""), feed(count.format(7)), httpx.Response(200, text="<html/>")):
        with pytest.raises(UpstreamError):
            await _ask(*search, reply)


@pytest.mark.parametrize("page", ["<html>Access denied</html>", '{"error": "busy"}', ""])
async def test_a_foreign_page_is_not_a_pubmed_abstract(settings, page) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("esummary.fcgi"):
            return httpx.Response(200, json={"result": {"12345": {"title": "Asthma"}}})
        return httpx.Response(200, text=page)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    result = await call_adapter(PubMedAdapter(http), "articles.get", {"pmid": "12345"})
    await http.close()
    assert result.data["summary"]["title"] == "Asthma"
    assert result.data["abstract"] is None
    assert "could not be read" in result.data["note"]
