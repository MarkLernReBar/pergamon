from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.registration_rights import EpoPatentRegister

_SEP = "\u001f"
_PUB = "http://data.epo.org/linked-data/data/publication/EP/{n}/{k}/-"
_TERMS = "https://www.epo.org/en/searching-for-patents/data/linked-open-data"


def _lit(value: str) -> dict[str, str]:
    return {"type": "literal", "value": value}


def _row(number: str, kind: str, **overrides: str | None) -> dict[str, dict[str, str]]:
    cells: dict[str, str | None] = {
        "pub": _PUB.format(n=number, k=kind),
        "label": f"EP {number} {kind}",
        "kind": kind,
        "date": "2003-02-12",
        "app": "http://data.epo.org/linked-data/id/application/EP/99203729",
        "filing": "1999-11-08",
        "grant": "2003-02-12",
        "titles": _SEP.join(
            ("de|Vorrichtung zur Herstellung von Ziegeln", "en|Apparatus for green bricks")
        ),
        "applicants": "Beheermaatschappij De Boer Nijmegen B.V.",
        "inventors": _SEP.join(("Kosman, Wilhelmus", "Jansen, Piet")),
        "cited": _SEP.join(
            (
                _PUB.format(n="0680812", k="A1"),
                "http://data.epo.org/linked-data/data/publication/NL/9400663/A/-",
            )
        ),
    }
    cells.update(overrides)
    return {name: _lit(value) for name, value in cells.items() if value is not None}


def _sparql(*rows: dict[str, dict[str, str]]) -> httpx.Response:
    return httpx.Response(
        200,
        json={"head": {"vars": []}, "results": {"bindings": list(rows)}},
        headers={"content-type": "application/sparql-results+json"},
    )


async def _call(
    settings,
    handler,
    capability: str,
    options: dict[str, object],
):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(EpoPatentRegister(http), capability, options)
    finally:
        await http.close()


async def test_get_reads_every_kind_and_reports_grant_evidence(settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _sparql(
            _row("1000000", "A1", date="2000-05-17"),
            _row("1000000", "B1"),
        )

    result = await _call(settings, handler, "patents.get", {"publication": "ep 1000000"})

    (request,) = seen
    assert request.url.host == "data.epo.org" and request.url.path == "/linked-data/query"
    assert request.headers["accept"] == "application/sparql-results+json"
    query = request.url.params["query"]
    assert _PUB.format(n="1000000", k="A1") in query
    assert _PUB.format(n="1000000", k="B1") in query
    assert "p:citesPatentPublication" in query
    first, second = result.data["records"]  # type: ignore[index]
    assert first["id"] == "EP1000000A1" and first["citation"] == "EP 1000000 A1"
    assert first["title"] == "Apparatus for green bricks"
    assert first["titles"]["de"].startswith("Vorrichtung")
    assert first["applicants"] == ["Beheermaatschappij De Boer Nijmegen B.V."]
    assert first["inventors"] == ["Kosman, Wilhelmus", "Jansen, Piet"]
    assert (first["filing_date"], first["publication_date"]) == ("1999-11-08", "2000-05-17")
    assert first["grant_date"] == "2003-02-12" and first["status"] == "granted"
    assert first["application_number"] == "EP99203729"
    assert first["cited_publications"] == ["EP 0680812 A1", "NL 9400663 A"]
    assert first["cited_publication_count"] == 2
    assert first["url"] == "https://data.epo.org/linked-data/data/publication/EP/1000000/A1"
    assert second["publication_kind"] == "B1"
    assert "lapsed" in result.data["status_note"]  # type: ignore[index,operator]
    assert result.source_urls == [str(request.url)]
    assert result.data["terms_url"] == _TERMS
    document = result.primitives[0]
    assert document.kind == "document" and document.provider == "epo-patents"
    assert document.identifiers == {
        "epo_publication": "EP1000000A1",
        "epo_application": "EP99203729",
    }
    assert document.attributes["applicants"] == ["Beheermaatschappij De Boer Nijmegen B.V."]
    assert document.published_at is not None and document.published_at.year == 2000


async def test_get_with_kind_pads_the_number_and_asks_for_one_publication(settings) -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["query"])
        return _sparql(_row("0769357", "A1", app=None, filing=None, grant=None))

    result = await _call(settings, handler, "patents.get", {"publication": "EP 769357 a1"})

    (query,) = queries
    assert _PUB.format(n="0769357", k="A1") in query and "B1" not in query
    (record,) = result.data["records"]  # type: ignore[index]
    assert record["status"] == "status_unavailable" and record["grant_date"] is None
    assert record["application_number"] is None
    assert "epo_application" not in result.primitives[0].identifiers


async def test_get_reports_a_publication_the_register_does_not_hold(settings) -> None:
    with pytest.raises(ResourceNotFound):
        await _call(settings, lambda r: _sparql(), "patents.get", {"publication": "EP9999999"})


async def test_get_rejects_rows_for_another_publication(settings) -> None:
    with pytest.raises(UpstreamError, match="different publication"):
        await _call(
            settings,
            lambda r: _sparql(_row("2000000", "B1")),
            "patents.get",
            {"publication": "EP1000000"},
        )


@pytest.mark.parametrize(
    "value",
    ["US1000000", "EP12345678", "EP1000000 C1", "EP", "1000000 A1; DROP", "EP1000000>"],
)
def test_publication_must_be_an_ep_number(settings, value: str) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    model = EpoPatentRegister(http).capability("patents.get").input_model
    with pytest.raises(ValidationError):
        model.model_validate({"publication": value})
    with pytest.raises(ValidationError):
        model.model_validate({"publication": "EP1000000", "extra": 1})


async def test_applicant_search_is_exact_escaped_and_paged(settings) -> None:
    seen: list[httpx.Request] = []
    rows = [
        _row(f"{4763000 + i}", "A1", cited=None, grant=None, date="2026-09-02") for i in range(26)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _sparql(*rows)

    result = await _call(
        settings,
        handler,
        "patents.by_applicant",
        {"applicant": 'Acme "Bricks" \\ Ltd', "page": 3},
    )

    (request,) = seen
    query = request.url.params["query"]
    assert result.source_urls == [str(request.url)]
    assert result.data["terms_url"] == _TERMS
    assert '"Acme \\"Bricks\\" \\\\ Ltd"' in query
    assert '"ACME \\"BRICKS\\" \\\\ LTD"' in query
    assert "LIMIT 26 OFFSET 50" in query and "ORDER BY DESC(?date)" in query
    assert "citesPatentPublication" not in query
    records = result.data["records"]  # type: ignore[index]
    assert len(records) == 25 == len(result.primitives)
    assert records[0]["cited_publication_count"] is None
    assert records[0]["status"] == "status_unavailable"
    assert result.page is not None and result.page.next_cursor == "4"
    assert "Exact applicant name" in result.data["limitations"]  # type: ignore[index,operator]


async def test_applicant_search_ends_on_a_short_page_and_may_be_empty(settings) -> None:
    short = await _call(
        settings,
        lambda r: _sparql(_row("1000000", "B1", cited=None)),
        "patents.by_applicant",
        {"applicant": "Beheermaatschappij De Boer Nijmegen B.V."},
    )
    assert short.page is not None and short.page.next_cursor is None
    assert short.data["count"] == 1  # type: ignore[index]

    none = await _call(
        settings, lambda r: _sparql(), "patents.by_applicant", {"applicant": "No Such Applicant"}
    )
    assert none.data["records"] == [] and none.primitives == []  # type: ignore[index]


def test_applicant_options_reject_short_names_and_control_characters(settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    model = EpoPatentRegister(http).capability("patents.by_applicant").input_model
    for bad in ({"applicant": "ab"}, {"applicant": "Acme\nLtd"}, {"applicant": "Acme", "page": 0}):
        with pytest.raises(ValidationError):
            model.model_validate(bad)


async def test_upstream_failures_are_reported_not_hidden(settings) -> None:
    with pytest.raises(UpstreamError) as limited:
        await _call(
            settings,
            lambda r: httpx.Response(503, text="busy"),
            "patents.get",
            {"publication": "EP1000000"},
        )
    assert limited.value.upstream_status == 503

    with pytest.raises(UpstreamRejected):
        await _call(
            settings,
            lambda r: httpx.Response(400, text="bad query"),
            "patents.by_applicant",
            {"applicant": "Acme Ltd"},
        )

    with pytest.raises(UpstreamError, match="Invalid EPO linked data response"):
        await _call(
            settings,
            lambda r: httpx.Response(200, json={"results": {"bindings": [{"pub": "x"}]}}),
            "patents.get",
            {"publication": "EP1000000"},
        )

    with pytest.raises(UpstreamError, match="Unexpected EP publication label"):
        await _call(
            settings,
            lambda r: _sparql(_row("1000000", "B1", label="not a publication")),
            "patents.get",
            {"publication": "EP1000000"},
        )


def test_descriptor_records_terms_and_status_limit(settings) -> None:
    descriptor = EpoPatentRegister(HttpGateway(settings, resolve_dns=False)).descriptor
    assert descriptor.id == "epo-patents"
    assert [c.id for c in descriptor.capabilities] == ["patents.get", "patents.by_applicant"]
    assert descriptor.license is not None and "CC BY 4.0" in descriptor.license
    assert _TERMS in descriptor.license
    assert "No legal status" in descriptor.description
