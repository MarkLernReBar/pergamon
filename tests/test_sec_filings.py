from __future__ import annotations

from typing import cast

import httpx
import pytest
from conftest import call_adapter
from pydantic import JsonValue

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.errors import ProviderNotConfigured, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitive_mappers import build_primitive_mappers
from pergamon.primitives import Filing
from pergamon.providers.government import SECAdapter
from pergamon.sec_filings import filing_document_url, filing_index_url

TICKER_MAP = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
}

SUBMISSIONS: dict[str, JsonValue] = {
    "cik": "0000320193",
    "name": "Apple Inc.",
    "tickers": ["AAPL"],
    "exchanges": ["Nasdaq"],
    "filings": {
        "recent": {
            "accessionNumber": [
                "0000320193-26-000026",
                "0000320193-25-000079",
                "0000320193-25-000123",
            ],
            "form": ["10-K", "10-K", "4"],
            "filingDate": ["2026-11-03", "2025-10-31", "2025-10-01"],
            "reportDate": ["2026-09-26", "2025-09-27", "2025-09-30"],
            "acceptanceDateTime": [
                "2026-11-03T20:05:24.000Z",
                "2025-10-31T18:04:43.000Z",
                "2025-10-02T23:30:25.000Z",
            ],
            "primaryDocument": [
                "aapl-20260926.htm",
                "aapl-20250927.htm",
                "xslF345X06/form4.xml",
            ],
            "primaryDocDescription": ["10-K", "10-K", "FORM 4"],
            "fileNumber": ["001-36743", "001-36743", "001-36743"],
            "filmNumber": ["261400001", "251400002", "251400003"],
            "items": ["", "", ""],
            "size": [8_000_000, 7_000_000, 4_822],
            "isXBRL": [0, 0, 0],
            "isInlineXBRL": [1, 1, 0],
        },
        "files": [
            {
                "name": "CIK0000320193-submissions-001.json",
                "filingCount": 1287,
                "filingFrom": "1994-01-26",
                "filingTo": "2015-10-07",
            }
        ],
    },
}

PRIMARY_10K_2026 = (
    "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/aapl-20260926.htm"
)


def _configured(settings: Settings) -> Settings:
    return settings.model_copy(update={"contact_email": "test@example.com"})


def _handler(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/files/company_tickers.json":
            return httpx.Response(200, json=TICKER_MAP)
        if request.url.path == "/submissions/CIK0000320193.json":
            return httpx.Response(200, json=SUBMISSIONS)
        raise AssertionError(f"unexpected SEC request: {request.url}")

    return httpx.MockTransport(handle)


async def test_sec_filings_search_filters_forms_and_pages_newest_first(settings) -> None:
    configured = _configured(settings)
    requests: list[httpx.Request] = []
    http = HttpGateway(configured, transport=_handler(requests), resolve_dns=False)
    adapter = SECAdapter(configured, http)

    page = await call_adapter(
        adapter, "filings.search", {"identifier": "0000320193", "form": "10-k", "limit": 1}
    )
    second = await call_adapter(
        adapter,
        "filings.search",
        {"identifier": "0000320193", "form": "10-K", "limit": 1, "offset": 1},
    )
    beyond = await call_adapter(
        adapter,
        "filings.search",
        {"identifier": "0000320193", "form": "10-K", "offset": 50},
    )
    no_match = await call_adapter(
        adapter,
        "filings.search",
        {"identifier": "0000320193", "form": "S-1"},
    )
    await http.close()

    data = cast(dict[str, JsonValue], page.data)
    assert data["count"] == 1
    assert data["total"] == 2
    assert data["recent_filing_count"] == 3
    assert data["scope"] == "recent_submissions"
    assert data["older_filings_available"] is True
    assert data["older_filing_count"] == 1287
    first = cast(list[dict[str, JsonValue]], data["filings"])[0]
    assert first["accession_number"] == "0000320193-26-000026"
    assert first["primary_document_url"] == PRIMARY_10K_2026
    assert first["is_xbrl"] is False
    assert first["is_inline_xbrl"] is True
    assert page.page is not None
    assert page.page.total == 2
    assert page.page.next_cursor == "1"

    assert second.page is not None
    assert second.page.next_cursor is None
    second_data = cast(dict[str, JsonValue], second.data)
    assert inline(second_data, "filings", 0, "accession_number") == "0000320193-25-000079"

    assert beyond.data["count"] == 0
    assert beyond.data["filings"] == []
    assert beyond.data["total"] == 2
    assert beyond.page is not None
    assert beyond.page.next_cursor is None

    assert no_match.data["count"] == 0
    assert no_match.data["filings"] == []
    assert no_match.data["total"] == 0
    assert no_match.page is not None
    assert no_match.page.next_cursor is None


async def test_sec_filings_search_resolves_ticker_and_cites_both_sources(settings) -> None:
    configured = _configured(settings)
    requests: list[httpx.Request] = []
    http = HttpGateway(configured, transport=_handler(requests), resolve_dns=False)
    result = await call_adapter(
        SECAdapter(configured, http), "filings.search", {"identifier": "aapl", "limit": 2}
    )
    await http.close()

    assert [request.url.path for request in requests] == [
        "/files/company_tickers.json",
        "/submissions/CIK0000320193.json",
    ]
    assert result.source_urls == [
        "https://www.sec.gov/files/company_tickers.json",
        "https://data.sec.gov/submissions/CIK0000320193.json",
    ]
    assert result.data["count"] == 2
    assert result.data["total"] == 3
    assert result.data["company"] == {
        "cik": "0000320193",
        "name": "Apple Inc.",
        "tickers": ["AAPL"],
        "exchanges": ["Nasdaq"],
    }


async def test_sec_filings_search_requires_contact_email(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
        resolve_dns=False,
    )
    adapter = SECAdapter(settings, http)
    options = adapter.capability("filings.search").input_model(identifier="AAPL")
    with pytest.raises(ProviderNotConfigured):
        await adapter.execute("filings.search", options, request_id="test")
    await http.close()


async def test_sec_filings_search_does_not_hide_unknown_ticker(settings) -> None:
    configured = _configured(settings)

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/files/company_tickers.json"
        return httpx.Response(200, json=TICKER_MAP)

    http = HttpGateway(configured, transport=httpx.MockTransport(handle), resolve_dns=False)
    adapter = SECAdapter(configured, http)
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "filings.search", {"identifier": "NOPE"})
    await http.close()


async def test_sec_companies_get_is_preserved(settings) -> None:
    configured = _configured(settings)
    http = HttpGateway(configured, transport=_handler([]), resolve_dns=False)
    result = await call_adapter(
        SECAdapter(configured, http), "companies.get", {"identifier": "AAPL"}
    )
    await http.close()

    assert result.data == {"company": SUBMISSIONS}
    assert result.source_urls == [
        "https://www.sec.gov/files/company_tickers.json",
        "https://data.sec.gov/submissions/CIK0000320193.json",
    ]


async def test_sec_filings_map_to_typed_filing_primitives(settings) -> None:
    configured = _configured(settings)
    http = HttpGateway(configured, transport=_handler([]), resolve_dns=False)
    adapter = SECAdapter(configured, http)
    result = await call_adapter(
        adapter, "filings.search", {"identifier": "AAPL", "form": "10-K", "limit": 1}
    )
    await http.close()

    primitives = build_primitive_mappers().map(
        "sec", "filings.search", result.data, {"identifier": "AAPL", "form": "10-K"}
    )
    assert len(primitives) == 1
    filing = primitives[0]
    assert isinstance(filing, Filing)
    assert filing.kind == "filing"
    assert filing.form_type == "10-K"
    assert filing.entity_name == "Apple Inc."
    assert filing.accession_number == "0000320193-26-000026"
    assert filing.url == PRIMARY_10K_2026
    assert filing.identifiers == {
        "cik": "0000320193",
        "accession_number": "0000320193-26-000026",
        "ticker": "AAPL",
    }
    assert filing.filed_at is not None
    assert filing.filed_at.isoformat() == "2026-11-03T00:00:00+00:00"
    assert filing.period_end is not None
    assert filing.period_end.isoformat() == "2026-09-26T00:00:00+00:00"
    assert filing.published_at == filing.filed_at
    assert [document.rel for document in filing.documents] == [
        "primary_document",
        "filing_index",
    ]
    assert filing.documents[0].url == PRIMARY_10K_2026
    assert filing.documents[0].media_type == "text/html"
    assert filing.documents[1].url == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/"
    )
    assert "10-K" in (filing.summary or "")


async def test_sec_filings_search_over_http_returns_filing_primitive(settings) -> None:
    configured = _configured(settings)
    app = create_app(configured, http_transport=_handler([]), resolve_dns=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(
            "/v1/scrape",
            json={
                "provider": "sec",
                "capability": "filings.search",
                "options": {"identifier": "aapl", "form": "10-K", "limit": 1},
            },
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["page"] == {"next_cursor": "1", "total": 2}
    assert body["provenance"]["source_urls"] == [
        "https://www.sec.gov/files/company_tickers.json",
        "https://data.sec.gov/submissions/CIK0000320193.json",
    ]
    primitive = body["primitives"][0]
    assert primitive["kind"] == "filing"
    assert primitive["url"] == PRIMARY_10K_2026
    assert primitive["identifiers"]["accession_number"] == "0000320193-26-000026"


async def test_sec_filings_empty_recent_block_is_an_honest_empty_page(settings) -> None:
    configured = _configured(settings)
    payload: dict[str, JsonValue] = {
        "cik": "0000320193",
        "name": "Apple Inc.",
        "tickers": ["AAPL"],
        "filings": {"recent": {"accessionNumber": []}, "files": []},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/submissions/CIK0000320193.json"
        return httpx.Response(200, json=payload)

    http = HttpGateway(configured, transport=httpx.MockTransport(handle), resolve_dns=False)
    result = await call_adapter(
        SECAdapter(configured, http), "filings.search", {"identifier": "0000320193"}
    )
    await http.close()

    assert result.data["count"] == 0
    assert result.data["total"] == 0
    assert result.data["recent_filing_count"] == 0
    assert result.data["older_filings_available"] is False
    assert result.page is not None
    assert result.page.next_cursor is None


async def test_sec_filings_tolerate_short_columns(settings) -> None:
    configured = _configured(settings)
    payload: dict[str, JsonValue] = {
        "cik": "0000320193",
        "name": "Apple Inc.",
        "filings": {
            "recent": {
                "accessionNumber": ["0000320193-25-000123"],
                "form": [],
                "filingDate": ["2025-10-01"],
                "primaryDocument": [None],
            }
        },
    }

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    http = HttpGateway(configured, transport=httpx.MockTransport(handle), resolve_dns=False)
    result = await call_adapter(
        SECAdapter(configured, http), "filings.search", {"identifier": "0000320193"}
    )
    await http.close()

    entry = cast(list[dict[str, JsonValue]], result.data["filings"])[0]
    assert entry["form_type"] is None
    assert entry["primary_document_url"] is None
    assert entry["filing_index_url"] == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019325000123/"
    )


def inline(data: dict[str, JsonValue], key: str, index: int, field: str) -> JsonValue:
    entries = cast(list[dict[str, JsonValue]], data[key])
    return entries[index][field]


def test_sec_document_urls_reject_missing_parts() -> None:
    assert filing_document_url("320193", "0000320193-26-000026", "aapl-20260926.htm") == (
        PRIMARY_10K_2026
    )
    assert filing_document_url("0000320193", "000032019326000026", "aapl-20260926.htm") == (
        PRIMARY_10K_2026
    )
    assert filing_document_url("", "0000320193-26-000026", "aapl-20260926.htm") is None
    assert filing_document_url("320193", "not-an-accession", "aapl-20260926.htm") is None
    assert filing_document_url("320193", "0000320193-26-000026", "") is None
    assert filing_document_url("320193", "0000320193-26-000026", "../other/x.htm") is None
    assert filing_index_url("320193", "0000320193-26-000026") == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019326000026/"
    )


@pytest.mark.parametrize("issuer", ["AAPL", "Apple Inc.", "CIK 320193"])
async def test_ask_selects_latest_form_for_the_verified_issuer(settings, issuer):
    requests: list[httpx.Request] = []
    config = _configured(settings).model_copy(update={"enable_ask": True})
    app = create_app(config, http_transport=_handler(requests), resolve_dns=False)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        question = {"question": f"Find the latest 10-K for {issuer}"}
        preview = await client.post("/v1/ask", json={**question, "preview": True})
        assert preview.json()["coverage"]["possible_providers"] == ["sec"] and not requests
        report = (await client.post("/v1/ask", json=question)).raise_for_status().json()
        assert report["status"] == "complete", report["coverage"]
        row, = report["rows"]
        assert row["fields"]["url"]["value"] == PRIMARY_10K_2026
        assert row["fields"]["form_type"]["value"] == "10-K"
        if issuer.startswith("CIK"):
            assert len(requests) == 1
        else:
            assert row["links"]["issuer"]["status"] == "match"
            assert row["fields"]["issuer_cik"]["source"] != row["fields"]["url"]["source"]


async def test_company_prefix_stays_a_candidate_without_a_filing(settings):
    requests: list[httpx.Request] = []
    config = _configured(settings).model_copy(update={"enable_ask": True})
    app = create_app(config, http_transport=_handler(requests), resolve_dns=False)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        result = await client.post("/v1/ask", json={"question": "Apple's latest 10-K"})
        report = result.raise_for_status().json()
        assert report["status"] == "partial"
        assert report["rows"][0]["fields"]["title"]["confidence"] == "candidate"
        assert len(requests) == 1


def test_unspecified_annual_report_does_not_assume_a_us_10k():
    from pergamon.intent import interpret

    for question in ("Oxfam's latest annual report", "Find the latest annual report for Barclays"):
        route = interpret(question)
        assert route and route.clarify and not route.calls
    for form in ("10-K", "20-F", "40-F"):
        route = interpret(f"Find the latest {form} for CIK:320193")
        assert route and route.calls[0].options["form"] == form


@pytest.mark.parametrize(
    "filings",
    [
        None,
        [],
        {"files": []},
        {"recent": {}, "files": []},
        {"recent": {"accession": ["0000320193-25-000123"]}, "files": []},
        {"recent": {"accessionNumber": [None], "form": ["10-K"]}, "files": []},
        {"recent": {"accessionNumber": ["0000320193-25-000123"]}, "files": []},
    ],
)
async def test_sec_filings_changed_feed_is_an_error(settings, filings) -> None:
    configured = _configured(settings)
    payload = {"cik": "0000320193", "name": "Apple Inc.", "filings": filings}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    http = HttpGateway(configured, transport=transport, resolve_dns=False)
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(
            SECAdapter(configured, http),
            "filings.search",
            {"identifier": "0000320193", "form": "10-K"},
        )
    await http.close()


async def test_sec_filings_say_what_was_left_out(settings) -> None:
    configured = _configured(settings)
    payload = {
        "cik": "0000320193",
        "name": "Apple Inc.",
        "filings": {
            "recent": {
                "accessionNumber": ["0000320193-25-000123", None, "0000320193-25-000124"],
                "form": ["10-K", "4", None],
            }
        },
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    http = HttpGateway(configured, transport=transport, resolve_dns=False)
    result = await call_adapter(
        SECAdapter(configured, http),
        "filings.search",
        {"identifier": "0000320193", "form": "10-K"},
    )
    await http.close()
    assert result.data["count"] == 1
    assert result.data["note"] == (
        "1 filings could not be read and were left out. "
        "1 records have no form type and were left out."
    )
    # The feed did not list older files, so nothing is claimed about them.
    assert result.data["older_filings_available"] is None
    assert result.data["older_filing_count"] is None
