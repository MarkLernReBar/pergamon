from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from pydantic import JsonValue, ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.gleif_parents import GLEIFParentsOptions
from pergamon.providers.registries import GLEIFAdapter

CHILD = "6354003LMZZAKOPXLX69"
PARENT = "INR2EJN1ERAN0W5ZP974"
OTHER_PARENT = "529900T8BM49AURSDO55"
BASE = "/api/v1/lei-records"
EVIL = "https://evil.example/steal"

Handler = Callable[[httpx.Request], httpx.Response]


def _record(
    lei: str,
    name: str,
    *,
    direct: dict[str, str] | None = None,
    ultimate: dict[str, str] | None = None,
    country: str = "US",
    registration: str = "ISSUED",
) -> dict[str, JsonValue]:
    relationships: dict[str, JsonValue] = {
        "managing-lou": {"links": {"related": EVIL}},
    }
    if direct is not None:
        relationships["direct-parent"] = {"links": dict(direct)}
    if ultimate is not None:
        relationships["ultimate-parent"] = {"links": dict(ultimate)}
    return {
        "data": {
            "type": "lei-records",
            "id": lei,
            "attributes": {
                "lei": lei,
                "entity": {
                    "legalName": {"name": name, "language": "en"},
                    "legalAddress": {"country": country, "city": "Redmond"},
                    "jurisdiction": country,
                    "status": "ACTIVE",
                },
                "registration": {"status": registration},
            },
            "relationships": relationships,
        }
    }


def _relationship(child: str, parent: str, kind: str, *, parent_type: str = "LEI") -> JsonValue:
    return {
        "data": {
            "type": "relationship-records",
            "attributes": {
                "validFrom": "2026-02-07T00:00:00Z",
                "validTo": None,
                "relationship": {
                    "startNode": {"id": child, "type": "LEI"},
                    "endNode": {"id": parent, "type": parent_type},
                    "type": kind,
                    "status": "ACTIVE",
                    "periods": [
                        {"startDate": "2025-03-06T00:00:00Z", "type": "RELATIONSHIP_PERIOD"}
                    ],
                },
                "registration": {
                    "status": "PUBLISHED",
                    "lastUpdateDate": "2025-03-06T09:25:59Z",
                    "corroborationLevel": "ENTITY_SUPPLIED_ONLY",
                    "corroborationDocuments": "ACCOUNTS_FILING",
                    "corroborationReference": "10-K",
                },
            },
        }
    }


def _exception(
    lei: str, category: str, reason: str, reference: str | None = None
) -> JsonValue:
    return {
        "data": {
            "type": "reporting-exceptions",
            "attributes": {
                "validFrom": None,
                "validTo": None,
                "lei": lei,
                "category": category,
                "reason": reason,
                "reference": reference,
            },
        }
    }


REL_LINKS = {"relationship-record": EVIL, "lei-record": EVIL}
EXC_LINKS = {"reporting-exception": EVIL}
DIRECT_REL = "IS_DIRECTLY_CONSOLIDATED_BY"
ULTIMATE_REL = "IS_ULTIMATELY_CONSOLIDATED_BY"
DIRECT_CAT = "DIRECT_ACCOUNTING_CONSOLIDATION_PARENT"
ULTIMATE_CAT = "ULTIMATE_ACCOUNTING_CONSOLIDATION_PARENT"


async def _run(
    settings,
    routes: dict[str, httpx.Response],
    lei: str = CHILD,
) -> tuple[object, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "api.gleif.org"
        assert request.url.scheme == "https"
        return routes.get(request.url.path, httpx.Response(404, json={"errors": []}))

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = GLEIFAdapter(http)
    options = GLEIFParentsOptions(lei=lei)
    try:
        result = await adapter.execute("lei-records.parents", options, request_id="test")
    finally:
        await http.close()
    return result, requests


def _json(body: JsonValue, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def _subsidiary_routes() -> dict[str, httpx.Response]:
    return {
        f"{BASE}/{CHILD}": _json(
            _record(CHILD, "GITHUB INC", direct=REL_LINKS, ultimate=REL_LINKS)
        ),
        f"{BASE}/{CHILD}/direct-parent-relationship": _json(
            _relationship(CHILD, PARENT, DIRECT_REL)
        ),
        f"{BASE}/{CHILD}/ultimate-parent-relationship": _json(
            _relationship(CHILD, PARENT, ULTIMATE_REL)
        ),
        f"{BASE}/{PARENT}": _json(_record(PARENT, "MICROSOFT CORPORATION")),
    }


def _exception_routes(reason: str = "NON_CONSOLIDATING") -> dict[str, httpx.Response]:
    return {
        f"{BASE}/{PARENT}": _json(
            _record(PARENT, "MICROSOFT CORPORATION", direct=EXC_LINKS, ultimate=EXC_LINKS)
        ),
        f"{BASE}/{PARENT}/direct-parent-reporting-exception": _json(
            _exception(PARENT, DIRECT_CAT, reason)
        ),
        f"{BASE}/{PARENT}/ultimate-parent-reporting-exception": _json(
            _exception(PARENT, ULTIMATE_CAT, reason)
        ),
    }


async def test_reported_parents_bind_child_and_keep_roles_separate(settings) -> None:
    routes = _subsidiary_routes()
    routes[f"{BASE}/{CHILD}/ultimate-parent-relationship"] = _json(
        _relationship(CHILD, OTHER_PARENT, ULTIMATE_REL)
    )
    routes[f"{BASE}/{OTHER_PARENT}"] = _json(_record(OTHER_PARENT, "TOP HOLDING SA", country="FR"))
    result, requests = await _run(settings, routes)
    data = result.data  # type: ignore[attr-defined]
    assert data["lei"] == CHILD
    assert data["complete"] is True
    assert data["child"]["legal_name"] == "GITHUB INC"
    assert data["child"]["registration_status"] == "ISSUED"
    assert data["direct_parent"]["status"] == "parent_reported"
    assert data["direct_parent"]["category"] == DIRECT_CAT
    assert data["direct_parent"]["parent"]["lei"] == PARENT
    assert data["direct_parent"]["parent"]["legal_name"] == "MICROSOFT CORPORATION"
    assert data["direct_parent"]["relationship"]["type"] == DIRECT_REL
    assert data["ultimate_parent"]["parent"]["lei"] == OTHER_PARENT
    assert data["ultimate_parent"]["parent"]["country"] == "FR"
    assert data["ultimate_parent"]["relationship"]["type"] == ULTIMATE_REL
    assert "beneficial ownership" in data["scope"]
    # Child record, two relationship records and two distinct parent records; nothing else.
    assert [r.url.path for r in requests] == [
        f"{BASE}/{CHILD}",
        f"{BASE}/{CHILD}/direct-parent-relationship",
        f"{BASE}/{CHILD}/ultimate-parent-relationship",
        f"{BASE}/{PARENT}",
        f"{BASE}/{OTHER_PARENT}",
    ]


async def test_same_direct_and_ultimate_parent_is_fetched_once_with_stable_primitives(
    settings,
) -> None:
    result, requests = await _run(settings, _subsidiary_routes())
    assert len([r for r in requests if r.url.path == f"{BASE}/{PARENT}"]) == 1
    primitives = result.primitives  # type: ignore[attr-defined]
    by_id = {p.id: p for p in primitives}
    assert len(by_id) == len(primitives)
    assert set(by_id) == {
        f"gleif:{CHILD}",
        f"gleif:{PARENT}",
        f"gleif:direct-parent:{CHILD}",
        f"gleif:ultimate-parent:{CHILD}",
    }
    parent = by_id[f"gleif:{PARENT}"]
    assert parent.kind == "organization"
    assert parent.identifiers == {"lei": PARENT}
    assert parent.attributes["country"] == "US"
    assert parent.attributes["registration_status"] == "ISSUED"
    direct = by_id[f"gleif:direct-parent:{CHILD}"]
    assert direct.kind == "entity"
    assert direct.entity_type == "lei_parent_relationship"
    assert direct.attributes["role"] == "direct"
    assert direct.attributes["parent_lei"] == PARENT
    assert direct.attributes["child_lei"] == CHILD
    ultimate = by_id[f"gleif:ultimate-parent:{CHILD}"]
    assert ultimate.attributes["relationship_type"] == ULTIMATE_REL


async def test_reporting_exceptions_are_reported_for_both_roles(settings) -> None:
    result, requests = await _run(settings, _exception_routes(), lei=PARENT.lower())
    data = result.data  # type: ignore[attr-defined]
    for key, category in (("direct_parent", DIRECT_CAT), ("ultimate_parent", ULTIMATE_CAT)):
        role = data[key]
        assert role["status"] == "reporting_exception"
        assert role["parent"] is None
        assert role["reporting_exception"]["category"] == category
        assert role["reporting_exception"]["reason"] == "NON_CONSOLIDATING"
    assert len(requests) == 3
    entities = {p.id: p for p in result.primitives}  # type: ignore[attr-defined]
    direct = entities[f"gleif:direct-parent:{PARENT}"]
    assert direct.entity_type == "lei_parent_reporting_exception"
    assert direct.attributes["exception_reason"] == "NON_CONSOLIDATING"
    assert direct.attributes["parent_lei"] is None


async def test_exception_reference_is_preserved_for_all_reasons(settings) -> None:
    routes = _exception_routes()
    routes[f"{BASE}/{PARENT}/direct-parent-reporting-exception"] = _json(
        _exception(PARENT, DIRECT_CAT, "NO_LEI", "Parent Holdings Ltd")
    )
    routes[f"{BASE}/{PARENT}/ultimate-parent-reporting-exception"] = _json(
        _exception(PARENT, ULTIMATE_CAT, "NATURAL_PERSONS", "Jane Doe jane@example.com")
    )
    result, _ = await _run(settings, routes, lei=PARENT)
    data = result.data  # type: ignore[attr-defined]
    assert data["direct_parent"]["reporting_exception"]["reference"] == "Parent Holdings Ltd"
    assert data["ultimate_parent"]["reporting_exception"]["reason"] == "NATURAL_PERSONS"
    assert (
        data["ultimate_parent"]["reporting_exception"]["reference"]
        == "Jane Doe jane@example.com"
    )
    assert "Jane Doe" in repr(result.primitives)  # type: ignore[attr-defined]


async def test_no_published_answer_is_unknown_not_no_parent(settings) -> None:
    routes = {f"{BASE}/{CHILD}": _json(_record(CHILD, "QUIET LLC"))}
    result, requests = await _run(settings, routes)
    data = result.data  # type: ignore[attr-defined]
    assert data["direct_parent"]["status"] == "not_published"
    assert data["ultimate_parent"]["status"] == "not_published"
    assert data["complete"] is True
    assert len(requests) == 1
    kinds = {p.id: p.entity_type for p in result.primitives if p.kind == "entity"}  # type: ignore[attr-defined]
    assert set(kinds.values()) == {"lei_parent_not_published"}


async def test_roles_can_differ_parent_for_direct_and_exception_for_ultimate(settings) -> None:
    routes = _subsidiary_routes()
    routes[f"{BASE}/{CHILD}"] = _json(
        _record(CHILD, "GITHUB INC", direct=REL_LINKS, ultimate=EXC_LINKS)
    )
    routes[f"{BASE}/{CHILD}/ultimate-parent-reporting-exception"] = _json(
        _exception(CHILD, ULTIMATE_CAT, "NON_PUBLIC")
    )
    result, _ = await _run(settings, routes)
    data = result.data  # type: ignore[attr-defined]
    assert data["direct_parent"]["status"] == "parent_reported"
    assert data["ultimate_parent"]["status"] == "reporting_exception"
    assert data["ultimate_parent"]["parent"] is None


async def test_relationship_and_exception_together_are_labelled_conflicting(settings) -> None:
    both = {**REL_LINKS, **EXC_LINKS}
    routes = _subsidiary_routes()
    routes[f"{BASE}/{CHILD}"] = _json(_record(CHILD, "GITHUB INC", direct=both, ultimate=REL_LINKS))
    routes[f"{BASE}/{CHILD}/direct-parent-reporting-exception"] = _json(
        _exception(CHILD, DIRECT_CAT, "NON_CONSOLIDATING")
    )
    result, _ = await _run(settings, routes)
    direct = result.data["direct_parent"]  # type: ignore[attr-defined]
    assert direct["status"] == "conflicting"
    assert direct["parent"]["lei"] == PARENT
    assert direct["reporting_exception"]["reason"] == "NON_CONSOLIDATING"


async def test_upstream_links_are_never_followed(settings) -> None:
    _, requests = await _run(settings, _subsidiary_routes())
    assert {r.url.host for r in requests} == {"api.gleif.org"}
    assert all(EVIL not in str(r.url) for r in requests)


async def test_missing_child_is_not_found(settings) -> None:
    with pytest.raises(ResourceNotFound):
        await _run(settings, {})


async def test_one_failed_role_is_labelled_and_not_cached(settings) -> None:
    routes = _subsidiary_routes()
    routes[f"{BASE}/{CHILD}/ultimate-parent-relationship"] = httpx.Response(500)
    result, _ = await _run(settings, routes)
    data = result.data  # type: ignore[attr-defined]
    assert data["complete"] is False
    assert data["direct_parent"]["status"] == "parent_reported"
    ultimate = data["ultimate_parent"]
    assert ultimate["status"] == "lookup_failed"
    assert ultimate["parent"] is None
    assert ultimate["failure"]["upstream_status"] == 500
    assert result.cache_ttl_seconds == 0  # type: ignore[attr-defined]
    entity = next(
        p for p in result.primitives if p.id == f"gleif:ultimate-parent:{CHILD}"  # type: ignore[attr-defined]
    )
    assert entity.entity_type == "lei_parent_lookup_failed"


async def test_all_roles_failing_raises_instead_of_returning_an_empty_answer(settings) -> None:
    routes = {
        f"{BASE}/{CHILD}": _json(
            _record(CHILD, "GITHUB INC", direct=REL_LINKS, ultimate=REL_LINKS)
        ),
        f"{BASE}/{CHILD}/direct-parent-relationship": httpx.Response(503),
        f"{BASE}/{CHILD}/ultimate-parent-relationship": httpx.Response(503),
    }
    with pytest.raises(UpstreamError):
        await _run(settings, routes)


async def test_unreadable_parent_record_keeps_the_lei_and_marks_incomplete(settings) -> None:
    routes = _subsidiary_routes()
    del routes[f"{BASE}/{PARENT}"]
    result, _ = await _run(settings, routes)
    data = result.data  # type: ignore[attr-defined]
    parent = data["direct_parent"]["parent"]
    assert parent["lei"] == PARENT
    assert data["complete"] is False
    assert result.cache_ttl_seconds == 0
    assert not any(url.endswith("/" + PARENT) for url in result.source_urls)
    assert parent["record_found"] is False
    assert parent["legal_name"] is None
    assert data["direct_parent"]["status"] == "parent_reported"


async def test_parent_record_server_error_marks_result_incomplete(settings) -> None:
    routes = _subsidiary_routes()
    routes[f"{BASE}/{PARENT}"] = httpx.Response(500)
    result, _ = await _run(settings, routes)
    data = result.data  # type: ignore[attr-defined]
    assert data["complete"] is False
    assert data["direct_parent"]["failure"]["upstream_status"] == 500
    assert data["direct_parent"]["parent"]["lei"] == PARENT
    assert result.cache_ttl_seconds == 0  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(
            lambda rel: _relationship(CHILD, PARENT, ULTIMATE_REL), id="role-conflated"
        ),
        pytest.param(
            lambda rel: _relationship("529900T8BM49AURSDO55", PARENT, DIRECT_REL),
            id="different-child",
        ),
        pytest.param(
            lambda rel: _relationship(CHILD, "https://evil.example/x", DIRECT_REL),
            id="end-node-not-an-lei",
        ),
        pytest.param(
            lambda rel: _relationship(CHILD, PARENT, DIRECT_REL, parent_type="URL"),
            id="end-node-type",
        ),
    ],
)
async def test_inconsistent_relationship_records_are_rejected(settings, mutate) -> None:
    routes = _subsidiary_routes()
    routes[f"{BASE}/{CHILD}/direct-parent-relationship"] = _json(mutate(None))
    routes[f"{BASE}/{CHILD}/ultimate-parent-relationship"] = _json(
        _relationship(CHILD, PARENT, DIRECT_REL)  # wrong type for the ultimate role as well
    )
    with pytest.raises(UpstreamError):
        await _run(settings, routes)


async def test_wrong_exception_category_is_not_accepted_as_the_other_role(settings) -> None:
    routes = _exception_routes()
    routes[f"{BASE}/{PARENT}/direct-parent-reporting-exception"] = _json(
        _exception(PARENT, ULTIMATE_CAT, "NON_CONSOLIDATING")
    )
    result, _ = await _run(settings, routes, lei=PARENT)
    data = result.data  # type: ignore[attr-defined]
    assert data["direct_parent"]["status"] == "lookup_failed"
    assert data["ultimate_parent"]["status"] == "reporting_exception"
    assert data["complete"] is False


async def test_returned_record_must_match_requested_lei(settings) -> None:
    routes = {f"{BASE}/{CHILD}": _json(_record(OTHER_PARENT, "SOMEONE ELSE"))}
    with pytest.raises(UpstreamError):
        await _run(settings, routes)


@pytest.mark.parametrize(
    "lei", ["", "SHORT", "6354003LMZZAKOPXLX6", "6354003LMZZAKOPXLX69X", CHILD + "/"]
)
def test_options_reject_malformed_lei(lei: str) -> None:
    with pytest.raises(ValidationError):
        GLEIFParentsOptions(lei=lei)


def test_options_reject_extra_fields() -> None:
    with pytest.raises(ValidationError):
        GLEIFParentsOptions.model_validate({"lei": CHILD, "url": EVIL})


def test_capability_is_registered_and_existing_ones_are_unchanged(settings) -> None:
    adapter = GLEIFAdapter(HttpGateway(settings, resolve_dns=False))
    ids = [c.id for c in adapter.descriptor.capabilities]
    assert ids == ["lei-records.search", "lei-records.get", "lei-records.parents"]
    assert adapter.primitive_capabilities() == {"lei-records.parents"}


def test_workflow_joins_both_roles_even_with_a_small_starting_window(settings):
    from fastapi.testclient import TestClient

    from pergamon.app import create_app

    routes = _subsidiary_routes()
    seen = []

    def respond(request):
        seen.append(request.url.path)
        return routes[request.url.path]

    app = create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    with TestClient(app) as api:
        result = (
            api.post(
                "/v1/workflows/run",
                json={"workflow": "company", "limit": 1, "inputs": {"lei": CHILD}},
            )
            .raise_for_status()
            .json()
        )
    assert seen.count(f"{BASE}/{PARENT}") == 1
    assert result["status"] == "complete"
    entity, direct, ultimate = result["rows"]
    assert entity["fields"]["identifiers"]["value"] == {"lei": CHILD}
    for label, row in zip(("direct", "ultimate"), (direct, ultimate), strict=True):
        assert row["fields"]["role"]["value"] == label
        assert row["fields"]["parent.title"]["record_id"] == "gleif:" + PARENT
        assert row["fields"]["parent_lei"]["value"] == PARENT
        assert row["links"]["parent"]["status"] == "match"


def test_ambiguous_workflow_name_does_not_follow_a_parent(settings):
    from fastapi.testclient import TestClient

    from pergamon.app import create_app

    seen = []

    def respond(request):
        seen.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "data": [_record(lei, "SHARED NAME")["data"] for lei in (CHILD, PARENT)],
                "meta": {"pagination": {"currentPage": 1, "lastPage": 1, "total": 2}},
            },
        )

    app = create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    with TestClient(app) as api:
        result = (
            api.post(
                "/v1/workflows/run",
                json={"workflow": "company", "inputs": {"legal_name": "Shared Name"}},
            )
            .raise_for_status()
            .json()
        )
    assert result["status"] == "partial" and len(result["rows"]) == 2
    assert all(row["fields"]["title"]["confidence"] == "candidate" for row in result["rows"])
    assert seen == [BASE]


@pytest.mark.parametrize(
    "relationships", [None, {}, {"direct-parent": {"link": {}}, "ultimate-parent": {"link": {}}}]
)
async def test_changed_relationships_are_not_reported_as_no_parent(settings, relationships) -> None:
    record = _record(CHILD, "QUIET LLC")
    record["data"]["relationships"] = relationships  # type: ignore[index]
    with pytest.raises(UpstreamError):
        await _run(settings, {f"{BASE}/{CHILD}": _json(record)})
