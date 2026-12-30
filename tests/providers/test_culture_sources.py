from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.culture_sources import (
    ArchiveCapturesOptions,
    ArchiveItemOptions,
    ArticAdapter,
    ArtworkOptions,
    ClevelandArtAdapter,
    InternetArchiveAdapter,
    LocAdapter,
    LocSearchOptions,
    OpenLibraryAdapter,
    SearchOptions,
    WorkOptions,
)


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_openlibrary_search_normalizes_works_and_primitives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search.json"
        assert request.url.params["q"] == "octavia butler"
        assert request.url.params["limit"] == "2"
        assert request.url.params["page"] == "1"
        assert "key" in request.url.params["fields"]
        return httpx.Response(
            200,
            json={
                "numFound": 3,
                "docs": [
                    {
                        "key": "/works/OL35623W",
                        "title": "Parable of the Sower",
                        "author_name": ["Octavia E. Butler"],
                        "first_publish_year": 1993,
                        "edition_count": 23,
                        "subject": ["Science fiction", "Dystopias"],
                    }
                ],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        OpenLibraryAdapter(http), "books.search", {"query": "octavia butler", "limit": 2}
    )
    await http.close()

    item = result.data["items"][0]
    assert item["id"] == "OL35623W"
    assert item["creators"] == ["Octavia E. Butler"]
    assert item["date"] == "1993"
    assert item["url"] == "https://openlibrary.org/works/OL35623W"
    assert result.data["total"] == 3
    assert result.page is not None and result.page.next_cursor == "2"
    assert result.source_urls[0].startswith("https://openlibrary.org/search.json?")
    assert "octavia+butler" in result.source_urls[0]
    assert result.primitives[0].kind == "publication"
    assert result.primitives[0].authors == ["Octavia E. Butler"]


async def test_openlibrary_work_reads_author_keys(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/works/OL35623W.json"
        return httpx.Response(
            200,
            json={
                "title": "Parable of the Sower",
                "first_publish_date": "1993",
                "subjects": ["Science fiction"],
                "authors": [{"author": {"key": "/authors/OL43340A"}}],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        OpenLibraryAdapter(http), "works.get", {"work_id": "/works/OL35623W"}
    )
    await http.close()

    item = result.data["item"]
    assert item["id"] == "OL35623W"
    assert item["author_keys"] == ["OL43340A"]
    assert result.primitives[0].attributes["author_keys"] == ["OL43340A"]


async def test_openlibrary_missing_work_is_not_found(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(404))
    with pytest.raises(ResourceNotFound):
        await call_adapter(OpenLibraryAdapter(http), "works.get", {"work_id": "OL1W"})
    await http.close()


def test_search_options_reject_unbounded_input() -> None:
    with pytest.raises(ValidationError):
        SearchOptions(query="x", limit=500)
    with pytest.raises(ValidationError):
        SearchOptions(query="x", page=0)
    with pytest.raises(ValidationError):
        WorkOptions(work_id="../../etc/passwd")


async def test_internet_archive_search_compacts_docs(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/advancedsearch.php"
        assert request.url.params["q"] == 'subject:("jazz")'
        assert request.url.params["rows"] == "2"
        assert request.url.params["page"] == "1"
        assert request.url.params["output"] == "json"
        assert "identifier" in request.url.params["fl"]
        return httpx.Response(
            200,
            json={
                "response": {
                    "numFound": 10,
                    "docs": [
                        {
                            "identifier": "LSC112018",
                            "title": "Jazz Ensemble Concert",
                            "creator": "SFAJZZ",
                            "date": "2000-01-01T00:00:00Z",
                            "mediatype": "image",
                            "subject": ["Jazz", "Concerts"],
                        }
                    ],
                }
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        InternetArchiveAdapter(http), "items.search", {"query": 'subject:("jazz")', "limit": 2}
    )
    await http.close()

    item = result.data["items"][0]
    assert item["id"] == "LSC112018"
    assert item["creators"] == ["SFAJZZ"]
    assert item["url"] == "https://archive.org/details/LSC112018"
    assert item["kind"] == "image"
    assert result.data["total"] == 10
    assert result.primitives[0].document_type == "image"
    assert result.primitives[0].authors == ["SFAJZZ"]


async def test_internet_archive_item_metadata_and_missing_item(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/metadata/LSC112018"
        return httpx.Response(
            200,
            json={
                "metadata": {
                    "identifier": "LSC112018",
                    "title": "Jazz Ensemble Concert",
                    "creator": ["SFAJZZ"],
                    "mediatype": "image",
                    "publicdate": "2018-12-02 04:28:18",
                    "licenseurl": "https://creativecommons.org/publicdomain/zero/1.0/",
                }
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        InternetArchiveAdapter(http), "items.get", {"identifier": "LSC112018"}
    )
    await http.close()

    item = result.data["item"]
    assert item["license_url"].endswith("zero/1.0/")
    assert item["publicdate"] == "2018-12-02 04:28:18"
    assert "description" not in item

    http = gateway(settings, lambda request: httpx.Response(200, json={}))
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            InternetArchiveAdapter(http), "items.get", {"identifier": "missing-item"}
        )
    await http.close()


def test_internet_archive_identifier_is_constrained() -> None:
    with pytest.raises(ValidationError):
        ArchiveItemOptions(identifier="../../etc/passwd")


async def test_loc_search_uses_division_and_page(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/manuscripts/"
        assert request.url.params["q"] == "harlem"
        assert request.url.params["c"] == "2"
        assert request.url.params["sp"] == "2"
        assert request.url.params["fo"] == "json"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "id": "http://www.loc.gov/item/abc123/",
                        "title": "Harlem Renaissance scrapbook",
                        "date": "1935",
                        "url": "https://www.loc.gov/item/abc123/",
                        "contributor": ["hurston, zora neale"],
                        "original_format": ["manuscript"],
                        "access_restricted": False,
                        "item": {
                            "contributors": [
                                {"hurston, zora neale": "https://www.loc.gov/search/?fa=x"}
                            ],
                            "subjects": [{"harlem renaissance": "https://www.loc.gov/search/?fa=y"}],
                        },
                    }
                ],
                "pagination": {"total": 4},
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        LocAdapter(http),
        "items.search",
        {"query": "harlem", "collection": "manuscripts", "limit": 2, "page": 2},
    )
    await http.close()

    item = result.data["items"][0]
    assert item["id"] == "abc123"
    assert item["creators"] == ["hurston, zora neale"]
    assert item["subjects"] == ["harlem renaissance"]
    assert item["access_restricted"] is False
    assert result.data["collection"] == "manuscripts"
    assert result.page is not None and result.page.total == 4
    assert result.page.next_cursor is None


async def test_loc_item_facets_and_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/item/2023871300/"
        return httpx.Response(
            200,
            json={
                "item": {
                    "title": "Jazz on the screen",
                    "date": "2019",
                    "contributor_names": ["Meeker, David, author"],
                    "subjects": [{"jazz": "https://www.loc.gov/search/?fa=jazz"}],
                    "genre": ["filmography"],
                    "format": [{"book": "https://www.loc.gov/search/?fa=book"}],
                },
                "resources": [{"url": "https://www.loc.gov/resource/music.musihas-200028017/"}],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        LocAdapter(http), "items.get", {"item_id": "2023871300"}
    )
    await http.close()

    item = result.data["item"]
    assert item["kind"] == "filmography"
    assert item["creators"] == ["Meeker, David, author"]
    assert item["resource_urls"] == [
        "https://www.loc.gov/resource/music.musihas-200028017/"
    ]

    http = gateway(settings, lambda request: httpx.Response(404))
    with pytest.raises(ResourceNotFound):
        await call_adapter(LocAdapter(http), "items.get", {"item_id": "nope"})
    await http.close()


def test_loc_collection_is_constrained() -> None:
    with pytest.raises(ValidationError):
        LocSearchOptions(query="x", collection="everything")


async def test_artic_search_marks_index_total(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/artworks/search"
        assert request.url.params["q"] == "monet"
        return httpx.Response(
            200,
            json={
                "pagination": {"total": 133418, "limit": 1, "offset": 0},
                "data": [
                    {
                        "id": 16568,
                        "main_reference_number": "1933.1157",
                        "title": "Water Lilies",
                        "date_display": "1906",
                        "artist_display": "Claude Monet (French, 1840-1926)",
                        "classification_title": "oil on canvas",
                        "department_title": "Painting and Sculpture of Europe",
                        "is_public_domain": True,
                    }
                ],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        ArticAdapter(http), "artworks.search", {"query": "monet", "limit": 1}
    )
    await http.close()

    assert result.data["total"] is None
    assert result.data["index_total"] == 133418
    assert result.primitives[0].identifiers == {
        "artic_artwork": "16568", "artic_accession": "1933.1157"
    }
    item = result.data["items"][0]
    assert item["kind"] == "artwork"
    assert item["classification"] == "oil on canvas"
    assert result.primitives[0].document_type == "artwork"
    assert result.page is not None and result.page.total is None


async def test_artic_missing_artwork_is_not_found(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(404))
    with pytest.raises(ResourceNotFound):
        await call_adapter(ArticAdapter(http), "artworks.get", {"artwork_id": 1})
    with pytest.raises(ValidationError):
        ArtworkOptions(artwork_id=0)
    await http.close()


async def test_cleveland_search_paginates_with_skip(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/artworks/"
        assert request.url.params["q"] == "monet"
        assert request.url.params["limit"] == "2"
        assert request.url.params["skip"] == "2"
        return httpx.Response(
            200,
            json={
                "info": {"total": 28},
                "data": [
                    {
                        "id": 135382,
                        "accession_number": "1958.39",
                        "title": "The Red Kerchief",
                        "creation_date": "c. 1868-73",
                        "type": "Painting",
                        "share_license_status": "CC0",
                        "url": "https://clevelandart.org/art/1958.39",
                        "creators": [{"description": "Claude Monet (French, 1840-1926)"}],
                        "culture": ["France"],
                    }
                ],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        ClevelandArtAdapter(http),
        "artworks.search",
        {"query": "monet", "limit": 2, "page": 2},
    )
    await http.close()

    item = result.data["items"][0]
    assert item["id"] == "1958.39"
    assert item["identifiers"]["cleveland_athena_id"] == "135382"
    assert item["license_status"] == "CC0"
    assert item["creators"] == ["Claude Monet (French, 1840-1926)"]
    assert result.page is not None and result.page.total == 28


async def test_cleveland_missing_artwork_is_not_found(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(404))
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            ClevelandArtAdapter(http), "artworks.get", {"artwork_id": "1958.39"}
        )
    await http.close()


async def test_internet_archive_cdx_lists_web_captures(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "web.archive.org"
        assert request.url.path == "/cdx/search/cdx"
        assert request.url.params["url"] == "example.com"
        assert request.url.params["output"] == "json"
        assert request.url.params["limit"] == "2"
        return httpx.Response(
            200,
            json=[
                ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"],
                [
                    "com,example)/",
                    "20240102030405",
                    "http://example.com/",
                    "text/html",
                    "200",
                    "ABC",
                    "1234",
                ],
            ],
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        InternetArchiveAdapter(http), "captures.search", {"url": "example.com", "limit": 2}
    )
    await http.close()
    assert result.data["count"] == 1
    assert result.data["captures"][0]["timestamp"] == "20240102030405"
    assert result.primitives[0].kind == "document"
    assert result.primitives[0].identifiers["status_code"] == "200"
    assert result.primitives[0].published_at.year == 2024


def test_archive_captures_options_require_bounded_input() -> None:
    with pytest.raises(ValidationError):
        ArchiveCapturesOptions(url="bad url", limit=2)
    with pytest.raises(ValidationError):
        ArchiveCapturesOptions(url="example.com", limit=101)


async def test_captures_changed_list_raises_and_no_captures_stay_empty(settings) -> None:
    async def ask(body):
        http = gateway(settings, lambda request: httpx.Response(200, json=body))
        try:
            return await call_adapter(
                InternetArchiveAdapter(http), "captures.search", {"url": "example.com", "limit": 5}
            )
        finally:
            await http.close()

    header = ["urlkey", "timestamp", "original"]
    row = ["com,example)/", "20240101000000", "https://example.com/"]
    for body in ({"error": "busy"}, [{"timestamp": "1"}], [["a", "b"], ["1", "2"]], [header, [1]]):
        with pytest.raises(UpstreamError):
            await ask(body)
    assert (await ask([])).data["count"] == 0
    assert (await ask([header])).data["count"] == 0
    partial = await ask([header, row, ["short"]])
    assert partial.data["count"] == 1 and "1 of 2 rows" in partial.data["note"]


@pytest.mark.parametrize(
    ("adapter_type", "capability", "options"),
    [
        (OpenLibraryAdapter, "works.get", {"work_id": "OL1W"}),
        (InternetArchiveAdapter, "items.get", {"identifier": "sample"}),
        (LocAdapter, "items.get", {"item_id": "2020001"}),
        (ArticAdapter, "artworks.get", {"artwork_id": 1}),
        (ClevelandArtAdapter, "artworks.get", {"artwork_id": "1958.39"}),
    ],
)
async def test_a_record_that_cannot_be_read_is_not_a_missing_record(
    settings, adapter_type, capability, options
) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json={"message": "Busy"}))
    with pytest.raises(UpstreamError):
        await call_adapter(adapter_type(http), capability, options)
    await http.close()
