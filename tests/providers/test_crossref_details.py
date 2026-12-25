from __future__ import annotations

from urllib.parse import unquote

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.crossref_details import normalize_doi
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.mappers_scholarly import register
from pergamon.primitive_utils import PrimitiveMapperRegistry
from pergamon.providers.crossref import CrossrefAdapter

SUBJECT = "10.1000/original"
NOTICE = "10.1000/notice"


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def _updated_by() -> list[dict[str, object]]:
    return [
        {
            "DOI": NOTICE,
            "type": "retraction",
            "label": "Retraction",
            "source": "retraction-watch",
            "updated": {"date-time": "2010-02-06T00:00:00Z", "date-parts": [[2010, 2, 6]]},
            "record-id": "4036",
        }
    ]


def _notice_item() -> dict[str, object]:
    return {
        "DOI": NOTICE,
        "title": ["Retraction of the original"],
        "update-to": [
            {"DOI": SUBJECT, "type": "retraction", "label": "Retraction", "source": "publisher"},
            {"DOI": "10.1000/other", "type": "correction"},
        ],
    }


async def test_updates_reads_both_routes_and_keeps_every_asserting_route(settings) -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        if request.url.path == "/works":
            assert request.url.params["filter"] == f"updates:{SUBJECT}"
            assert request.url.params["rows"] == "5"
            return httpx.Response(
                200,
                json={"message": {"total-results": 1, "items": [_notice_item()]}},
            )
        assert unquote(request.url.raw_path.decode()) == f"/works/{SUBJECT}"
        return httpx.Response(
            200,
            json={
                "message": {
                    "DOI": SUBJECT,
                    "title": ["Original"],
                    "updated-by": _updated_by(),
                }
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        CrossrefAdapter(http),
        "works.updates",
        {"doi": f"https://doi.org/{SUBJECT}", "limit": 5},
    )
    await http.close()

    assert len(seen) == 2
    assert result.data["status"] == "updates_recorded"
    notices = result.data["updated_by"]
    assert isinstance(notices, list) and len(notices) == 1
    notice = notices[0]
    assert isinstance(notice, dict)
    assert notice["related_doi"] == NOTICE
    assert notice["type"] == "retraction"
    assert notice["source"] == "retraction-watch"
    assert notice["updated"] == "2010-02-06T00:00:00Z"
    assert notice["title"] == "Retraction of the original"
    assert notice["found_in"] == ["work", "filter:updates"]
    assert result.page is not None and result.page.total == 1
    assert result.page.next_cursor is None
    assert len(result.source_urls) == 2


async def test_updates_reads_notice_side_update_to(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/works":
            return httpx.Response(200, json={"message": {"total-results": 0, "items": []}})
        return httpx.Response(
            200,
            json={
                "message": {
                    "DOI": NOTICE,
                    "update-to": [{"DOI": SUBJECT, "type": "correction", "label": "Correction"}],
                }
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(CrossrefAdapter(http), "works.updates", {"doi": NOTICE})
    await http.close()

    assert result.data["status"] == "updates_recorded"
    assert result.data["updated_by"] == []
    targets = result.data["update_to"]
    assert isinstance(targets, list) and isinstance(targets[0], dict)
    assert targets[0]["related_doi"] == SUBJECT
    assert targets[0]["direction"] == "update-to"


async def test_updates_absence_is_not_a_clean_status(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/works":
            return httpx.Response(200, json={"message": {"total-results": 0, "items": []}})
        return httpx.Response(200, json={"message": {"DOI": SUBJECT, "title": ["Original"]}})

    http = _gateway(settings, handler)
    result = await call_adapter(CrossrefAdapter(http), "works.updates", {"doi": SUBJECT})
    await http.close()

    assert result.data["status"] == "none_recorded"
    assert result.data["updated_by"] == []
    assert "does not show" in str(result.data["caveat"])


@pytest.mark.parametrize(
    "message",
    [
        {"total-results": 1, "items": [{"doi": NOTICE, "updates": []}]},
        {"total-results": 1, "items": []},
    ],
)
async def test_updates_never_hides_a_notice_it_cannot_read(settings, message) -> None:
    work: dict[str, object] = {"DOI": SUBJECT, "title": ["Original"]}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"message": message if request.url.path == "/works" else work}
        )

    http = _gateway(settings, handler)
    with pytest.raises(UpstreamError, match="could not be read"):
        await call_adapter(CrossrefAdapter(http), "works.updates", {"doi": SUBJECT})

    work["updated-by"] = _updated_by()
    result = await call_adapter(CrossrefAdapter(http), "works.updates", {"doi": SUBJECT})
    await http.close()
    assert result.data["status"] == "updates_recorded"
    assert "could not be read" in str(result.data["limitations"])


async def test_updates_pages_notice_search_and_skips_it_for_comma_dois(settings) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.raw_path.decode().split("?")[0])
        if request.url.path == "/works":
            assert request.url.params["offset"] == "1"
            return httpx.Response(
                200,
                json={"message": {"total-results": 4, "items": [_notice_item()]}},
            )
        return httpx.Response(200, json={"message": {"DOI": SUBJECT}})

    http = _gateway(settings, handler)
    result = await call_adapter(
        CrossrefAdapter(http), "works.updates", {"doi": SUBJECT, "limit": 1, "offset": 1}
    )
    assert result.page is not None and result.page.next_cursor == "2"

    calls.clear()
    comma = await call_adapter(CrossrefAdapter(http), "works.updates", {"doi": "10.1000/a,b"})
    await http.close()
    assert calls == ["/works/10.1000%2Fa%2Cb"]
    notice_search = comma.data["notice_search"]
    assert isinstance(notice_search, dict)
    assert notice_search["ran"] is False
    assert "comma" in str(notice_search["note"])


async def test_updates_missing_doi_and_invalid_options(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(404, text="Resource not found."))
    with pytest.raises(ResourceNotFound):
        await call_adapter(CrossrefAdapter(http), "works.updates", {"doi": "10.1000/missing"})
    await http.close()
    with pytest.raises(ValidationError):
        CrossrefAdapter(http).capability("works.updates").input_model.model_validate(
            {"doi": "not-a-doi"}
        )


def test_normalize_doi_strips_resolver_prefixes() -> None:
    assert normalize_doi(" https://dx.doi.org/10.1/x ") == "10.1/x"
    assert normalize_doi("doi:10.1/x") == "10.1/x"


def _work_with_references(count: int) -> dict[str, object]:
    return {
        "DOI": SUBJECT,
        "title": ["Original"],
        "references-count": count + 1,
        "reference": [
            {
                "key": f"r{i}",
                "DOI": f"10.1000/ref{i}",
                "doi-asserted-by": "crossref",
                "article-title": f"Cited {i}",
                "journal-title": "J Cited",
                "author": "Smith",
                "year": "199" + str(i % 10),
            }
            for i in range(count)
        ]
        + [{"key": "no-doi", "unstructured": "Smith J. 1994. Book."}],
    }


async def test_references_paginate_and_map_to_publications(settings) -> None:
    work = _work_with_references(3)

    http = _gateway(settings, lambda request: httpx.Response(200, json={"message": work}))
    adapter = CrossrefAdapter(http)
    first = await call_adapter(adapter, "works.references", {"doi": SUBJECT, "limit": 3})
    second = await call_adapter(
        adapter, "works.references", {"doi": SUBJECT, "limit": 3, "offset": 3}
    )
    await http.close()

    assert first.data["reference_count"] == 4
    assert first.data["deposited"] == 4
    assert first.data["count"] == 3
    assert first.page is not None and first.page.next_cursor == "3"
    assert second.data["count"] == 1
    assert second.page is not None and second.page.next_cursor is None
    assert second.data["note"] is None

    registry = PrimitiveMapperRegistry()
    register(registry)
    primitives = registry.map("crossref", "works.references", first.data, {})
    assert [p.kind for p in primitives] == ["publication"] * 3
    assert primitives[0].doi == "10.1000/ref0"
    assert primitives[0].title == "Cited 0"
    assert primitives[0].labels == ["cited-reference"]
    assert primitives[0].attributes["cited_by_doi"] == SUBJECT
    tail = registry.map("crossref", "works.references", second.data, {})
    assert tail[0].title == "Smith J. 1994. Book."
    assert tail[0].url is None


async def test_references_not_exposed_is_reported_not_treated_as_zero(settings) -> None:
    http = _gateway(
        settings,
        lambda request: httpx.Response(
            200, json={"message": {"DOI": SUBJECT, "references-count": 40}}
        ),
    )
    result = await call_adapter(CrossrefAdapter(http), "works.references", {"doi": SUBJECT})
    await http.close()

    assert result.data["reference_count"] == 40
    assert result.data["deposited"] is None
    assert result.data["items"] == []
    assert "not evidence" in str(result.data["note"])
    assert result.page is not None and result.page.next_cursor is None


async def test_journal_works_filters_pages_and_maps(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/journals/01406736/works"
        assert request.url.params["filter"] == "from-pub-date:2020"
        assert request.url.params["rows"] == "2"
        assert request.url.params["offset"] == "4"
        assert request.url.params["query"] == "trial"
        return httpx.Response(
            200,
            json={
                "message": {
                    "total-results": 50,
                    "items": [
                        {"DOI": "10.1000/j1", "title": ["One"], "ISSN": ["0140-6736"]},
                        {"DOI": "10.1000/j2", "title": ["Two"], "ISSN": ["0140-6736"]},
                    ],
                }
            },
        )

    http = _gateway(settings, handler)
    result = await call_adapter(
        CrossrefAdapter(http),
        "journals.works",
        {
            "issn": "0140-6736",
            "limit": 2,
            "offset": 4,
            "filter": "from-pub-date:2020",
            "query": "trial",
        },
    )
    await http.close()

    assert result.data["count"] == 2
    assert result.data["total"] == 50
    assert result.page is not None and result.page.next_cursor == "6"
    assert result.source_urls[0].startswith("https://api.crossref.org/journals/01406736/works")
    registry = PrimitiveMapperRegistry()
    register(registry)
    primitives = registry.map("crossref", "journals.works", result.data, {})
    assert [getattr(p, "doi", None) for p in primitives] == ["10.1000/j1", "10.1000/j2"]


async def test_journal_works_unknown_issn_and_upstream_error(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(404, text="Resource not found."))
    with pytest.raises(ResourceNotFound):
        await call_adapter(CrossrefAdapter(http), "journals.works", {"issn": "0000-0000"})
    await http.close()

    http = _gateway(settings, lambda request: httpx.Response(200, content=b"not-json"))
    with pytest.raises(Exception) as caught:
        await call_adapter(CrossrefAdapter(http), "journals.works", {"issn": "0140-6736"})
    await http.close()
    assert getattr(caught.value, "code", None) == "upstream_error"


def test_updates_mapper_emits_one_publication_per_relation() -> None:
    registry = PrimitiveMapperRegistry()
    register(registry)
    data = {
        "doi": SUBJECT,
        "updated_by": [
            {
                "direction": "updated-by",
                "related_doi": NOTICE,
                "type": "retraction",
                "label": "Retraction",
                "updated": "2010-02-06T00:00:00Z",
                "title": None,
            }
        ],
        "update_to": [
            {"direction": "update-to", "related_doi": "10.1000/target", "type": "correction"}
        ],
    }
    primitives = registry.map("crossref", "works.updates", data, {})
    assert [p.labels for p in primitives] == [
        ["retraction", "updated-by"],
        ["correction", "update-to"],
    ]
    assert primitives[0].title == f"Retraction: {NOTICE}"
    assert primitives[0].published_at is not None
    assert primitives[0].attributes["subject_doi"] == SUBJECT
    assert len({p.id for p in primitives}) == 2


def test_filter_only_links_a_notice_to_its_own_subject():
    from pergamon.crossref_details import notices_from_filter_items

    assert notices_from_filter_items([_notice_item()], "10.1000/unrelated") == []
