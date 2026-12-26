from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from conftest import call_adapter
from pydantic import JsonValue, ValidationError

from pergamon.config import Settings
from pergamon.errors import ProviderNotConfigured, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Filing, Observation, Organization
from pergamon.providers.government import SECAdapter
from pergamon.sec_financials import SECConceptOptions, SECFilingsHistoryOptions

TICKERS: dict[str, JsonValue] = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
    "1": {"cik_str": 1018724, "ticker": "AMZN", "title": "AMAZON COM INC"},
    "2": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet Inc."},
    "3": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet Inc."},
    "4": {"cik_str": 1, "ticker": "APLE", "title": "Apple Hospitality REIT, Inc."},
    "5": {"cik_str": 2, "ticker": "PINE", "title": "Pineapple Holdings"},
}

OLDER_FILES: list[JsonValue] = [
    {
        "name": "CIK0000320193-submissions-001.json",
        "filingCount": 2,
        "filingFrom": "1994-01-26",
        "filingTo": "2006-03-01",
    },
    {
        "name": "CIK0000320193-submissions-002.json",
        "filingCount": 1,
        "filingFrom": "2006-03-02",
        "filingTo": "2014-12-31",
    },
]

SUBMISSIONS: dict[str, JsonValue] = {
    "cik": "0000320193",
    "name": "Apple Inc.",
    "tickers": ["AAPL"],
    "exchanges": ["Nasdaq"],
    "filings": {
        "recent": {
            "accessionNumber": ["0000320193-26-000026"],
            "form": ["10-K"],
            "filingDate": ["2026-11-03"],
            "primaryDocument": ["aapl-20260926.htm"],
        },
        "files": OLDER_FILES,
    },
}

OLDER_PAGE_002: dict[str, JsonValue] = {
    "accessionNumber": [
        "0001193125-09-153165",
        "0001193125-12-444068",
        "0001193125-11-001888",
    ],
    "form": ["10-K", "10-K", "8-K"],
    "filingDate": ["2009-07-22", "2012-10-31", "2011-01-18"],
    "reportDate": ["2009-06-27", "2012-09-29", ""],
    "primaryDocument": ["form10k.htm", "d411355d10k.htm", "d8k.htm"],
    "isXBRL": [0, 1, 0],
}

CONCEPT: dict[str, JsonValue] = {
    "cik": 320193,
    "taxonomy": "us-gaap",
    "tag": "AccountsPayableCurrent",
    "label": "Accounts Payable, Current",
    "description": "Carrying value of obligations incurred and payable.",
    "entityName": "Apple Inc.",
    "units": {
        "USD": [
            {
                "end": "2023-09-30",
                "val": 62611000000,
                "accn": "0000320193-23-000106",
                "fy": 2023,
                "fp": "FY",
                "form": "10-K",
                "filed": "2023-11-03",
                "frame": "CY2023Q3I",
            },
            {
                "end": "2024-09-28",
                "val": 68960000000,
                "accn": "0000320193-24-000123",
                "fy": 2024,
                "fp": "FY",
                "form": "10-K",
                "filed": "2024-11-01",
                "frame": "CY2024Q3I",
            },
            {
                "end": "2024-06-29",
                "val": 55000000000,
                "accn": "0000320193-24-000081",
                "fy": 2024,
                "fp": "Q3",
                "form": "10-Q",
                "filed": "2024-08-02",
            },
            # Same fact restated in a later filing of the same accession is not duplicated.
            {
                "end": "2024-06-29",
                "val": 55000000000,
                "accn": "0000320193-24-000081",
                "fy": 2024,
                "fp": "Q3",
                "form": "10-Q",
                "filed": "2024-08-02",
            },
            {"end": "2022-09-24", "accn": "0000320193-22-000108", "form": "10-K"},
            {"val": 1, "accn": "0000320193-21-000105", "form": "10-K"},
        ],
        "EUR": [],
    },
}

Handler = Callable[[httpx.Request], httpx.Response]


def make_adapter(settings: Settings, handler: Handler, *, contact: bool = True):
    configured = (
        settings.model_copy(update={"contact_email": "test@example.com"}) if contact else settings
    )
    http = HttpGateway(configured, transport=httpx.MockTransport(handler), resolve_dns=False)
    return SECAdapter(configured, http), http


def routes(requests: list[httpx.Request] | None = None) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        path = request.url.path
        if path == "/files/company_tickers.json":
            return httpx.Response(200, json=TICKERS)
        if path == "/submissions/CIK0000320193.json":
            return httpx.Response(200, json=SUBMISSIONS)
        if path == "/submissions/CIK0000320193-submissions-002.json":
            return httpx.Response(200, json=OLDER_PAGE_002)
        if path == "/submissions/CIK0000320193-submissions-001.json":
            return httpx.Response(
                200,
                json={"accessionNumber": ["0000320193-94-000016"], "form": ["10-K"]},
            )
        if path == "/api/xbrl/companyconcept/CIK0000320193/us-gaap/AccountsPayableCurrent.json":
            return httpx.Response(200, json=CONCEPT)
        return httpx.Response(404)

    return handler


def test_primitive_capabilities_list_only_the_new_operations(settings) -> None:
    adapter, _ = make_adapter(settings, routes())
    assert adapter.primitive_capabilities() == {
        "companies.by_revenue",
        "companies.revenue",
        "companies.search",
        "financials.concept",
        "filings.history",
    }
    ids = {capability.id for capability in adapter.descriptor.capabilities}
    assert {"companies.get", "filings.search"} <= ids


async def test_companies_search_by_ticker_merges_share_classes(settings) -> None:
    requests: list[httpx.Request] = []
    adapter, http = make_adapter(settings, routes(requests))
    result = await call_adapter(adapter, "companies.search", {"query": "goog"})
    await http.close()
    assert result.data["total"] == 1
    (row,) = result.data["companies"]
    assert row["cik"] == "0001652044" and row["match"] == "ticker"
    assert row["tickers"] == ["GOOGL", "GOOG"]
    (org,) = result.primitives
    assert isinstance(org, Organization)
    assert org.identifiers == {"cik": "0001652044", "ticker": "GOOGL"}
    assert result.source_urls == ["https://www.sec.gov/files/company_tickers.json"]
    assert requests[0].headers["user-agent"].endswith(" test@example.com")


async def test_companies_search_ranks_name_matches_and_pages(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    first = await call_adapter(adapter, "companies.search", {"query": "apple", "limit": 1})
    second = await call_adapter(
        adapter, "companies.search", {"query": "apple", "limit": 1, "offset": 1}
    )
    await http.close()
    # "Apple Inc." and "Apple Hospitality" are prefix matches; "Pineapple" is not a match.
    assert first.data["total"] == 2
    assert first.page is not None and first.page.next_cursor == "1" and first.page.total == 2
    assert [o.title for o in first.primitives] == ["Apple Hospitality REIT, Inc."]
    assert [o.title for o in second.primitives] == ["Apple Inc."]
    assert second.page is not None and second.page.next_cursor is None


async def test_companies_search_with_no_match_returns_empty_page(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    result = await call_adapter(adapter, "companies.search", {"query": "zzzz nothing"})
    await http.close()
    assert result.data["total"] == 0 and result.primitives == []
    assert result.page is not None and result.page.total == 0


async def test_financials_concept_returns_ordered_observations_with_provenance(
    settings,
) -> None:
    requests: list[httpx.Request] = []
    adapter, http = make_adapter(settings, routes(requests))
    result = await call_adapter(
        adapter,
        "financials.concept",
        {"cik": "320193", "concept": "AccountsPayableCurrent", "unit": "USD"},
    )
    await http.close()
    assert requests[0].url.path == (
        "/api/xbrl/companyconcept/CIK0000320193/us-gaap/AccountsPayableCurrent.json"
    )
    assert result.source_urls == [
        "https://data.sec.gov/api/xbrl/companyconcept/CIK0000320193/us-gaap/"
        "AccountsPayableCurrent.json"
    ]
    assert result.data["total"] == 3
    assert result.data["unusable_fact_count"] == 2
    assert result.data["available_units"] == ["EUR", "USD"]
    observations = result.primitives
    assert all(isinstance(item, Observation) for item in observations)
    assert [item.dimensions["end"] for item in observations] == [
        "2024-09-28",
        "2024-06-29",
        "2023-09-30",
    ]
    newest = observations[0]
    assert isinstance(newest, Observation)
    assert newest.metric == "us-gaap:AccountsPayableCurrent"
    assert newest.value == 68960000000 and newest.unit == "USD"
    assert newest.observed_at is not None and newest.observed_at.year == 2024
    assert newest.url == "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/"
    assert newest.identifiers["accession_number"] == "0000320193-24-000123"
    assert len({item.id for item in observations}) == 3


async def test_financials_concept_filters_form_and_pages(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    base = {"cik": "0000320193", "concept": "AccountsPayableCurrent", "unit": "USD"}
    tenk = await call_adapter(adapter, "financials.concept", {**base, "form": " 10-k "})
    paged = await call_adapter(adapter, "financials.concept", {**base, "limit": 2})
    rest = await call_adapter(adapter, "financials.concept", {**base, "limit": 2, "offset": 2})
    await http.close()
    assert tenk.data["total"] == 2 and tenk.data["unfiltered_total"] == 3
    assert {item.dimensions["form"] for item in tenk.primitives} == {"10-K"}
    assert paged.page is not None and paged.page.next_cursor == "2" and paged.page.total == 3
    assert len(rest.primitives) == 1 and rest.page is not None and rest.page.next_cursor is None


async def test_financials_concept_unknown_unit_lists_available_units(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    with pytest.raises(ResourceNotFound) as caught:
        await call_adapter(
            adapter,
            "financials.concept",
            {"cik": "320193", "concept": "AccountsPayableCurrent", "unit": "shares"},
        )
    await http.close()
    assert caught.value.details == {"available_units": ["EUR", "USD"]}


async def test_financials_concept_missing_concept_is_not_found(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    with pytest.raises(ResourceNotFound):
        await call_adapter(
            adapter,
            "financials.concept",
            {"cik": "320193", "concept": "NoSuchConcept", "unit": "USD"},
        )
    await http.close()


@pytest.mark.parametrize(
    "mutation",
    [{"cik": 999}, {"tag": "OtherTag"}, {"taxonomy": "dei"}],
)
async def test_financials_concept_rejects_response_for_another_subject(
    settings, mutation: dict[str, JsonValue]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**CONCEPT, **mutation})

    adapter, http = make_adapter(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(
            adapter,
            "financials.concept",
            {"cik": "320193", "concept": "AccountsPayableCurrent", "unit": "USD"},
        )
    await http.close()


@pytest.mark.parametrize(
    "options",
    [
        {"cik": "abc", "concept": "AccountsPayableCurrent", "unit": "USD"},
        {"cik": "12345678901", "concept": "AccountsPayableCurrent", "unit": "USD"},
        {"cik": "320193", "concept": "../submissions", "unit": "USD"},
        {"cik": "320193", "concept": "AccountsPayableCurrent", "unit": "US D"},
        {"cik": "320193", "taxonomy": "custom", "concept": "X", "unit": "USD"},
    ],
)
def test_concept_options_reject_unsafe_input(options: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        SECConceptOptions.model_validate(options)


async def test_filings_history_uses_newest_older_file_by_default(settings) -> None:
    requests: list[httpx.Request] = []
    adapter, http = make_adapter(settings, routes(requests))
    result = await call_adapter(adapter, "filings.history", {"identifier": "AAPL"})
    await http.close()
    assert [request.url.path for request in requests] == [
        "/files/company_tickers.json",
        "/submissions/CIK0000320193.json",
        "/submissions/CIK0000320193-submissions-002.json",
    ]
    assert result.source_urls[-1] == (
        "https://data.sec.gov/submissions/CIK0000320193-submissions-002.json"
    )
    assert result.data["scope"] == "older_submissions_file"
    assert result.data["file"]["name"] == "CIK0000320193-submissions-002.json"
    assert result.data["next_file"]["name"] == "CIK0000320193-submissions-001.json"
    assert len(result.data["available_files"]) == 2
    filings = result.primitives
    assert all(isinstance(item, Filing) for item in filings)
    assert [item.accession_number for item in filings] == [
        "0001193125-12-444068",
        "0001193125-11-001888",
        "0001193125-09-153165",
    ]
    newest = filings[0]
    assert isinstance(newest, Filing)
    assert newest.entity_name == "Apple Inc." and newest.form_type == "10-K"
    assert newest.identifiers["ticker"] == "AAPL"
    assert newest.url == (
        "https://www.sec.gov/Archives/edgar/data/320193/000119312512444068/d411355d10k.htm"
    )


async def test_filings_history_named_file_form_filter_and_paging(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    options = {
        "identifier": "0000320193",
        "file": "CIK0000320193-submissions-002.json",
        "form": "10-k",
        "limit": 1,
    }
    first = await call_adapter(adapter, "filings.history", options)
    second = await call_adapter(adapter, "filings.history", {**options, "offset": 1})
    older = await call_adapter(
        adapter,
        "filings.history",
        {"identifier": "320193", "file": "CIK0000320193-submissions-001.json"},
    )
    await http.close()
    assert first.page is not None and first.page.next_cursor == "1" and first.page.total == 2
    assert first.primitives[0].accession_number == "0001193125-12-444068"
    assert second.primitives[0].accession_number == "0001193125-09-153165"
    assert second.page is not None and second.page.next_cursor is None
    assert older.data["next_file"] is None
    assert older.primitives[0].accession_number == "0000320193-94-000016"


async def test_filings_history_refuses_file_not_on_the_feed(settings) -> None:
    requests: list[httpx.Request] = []
    adapter, http = make_adapter(settings, routes(requests))
    with pytest.raises(ResourceNotFound) as caught:
        await call_adapter(
            adapter,
            "filings.history",
            {"identifier": "320193", "file": "CIK0000999999-submissions-001.json"},
        )
    await http.close()
    assert caught.value.details == {
        "available_files": [
            "CIK0000320193-submissions-002.json",
            "CIK0000320193-submissions-001.json",
        ]
    }
    assert [request.url.path for request in requests] == ["/submissions/CIK0000320193.json"]


async def test_filings_history_ignores_feed_names_that_are_not_submission_files(
    settings,
) -> None:
    feed = {
        **SUBMISSIONS,
        "filings": {
            "recent": {},
            "files": [{"name": "../api/other.json", "filingFrom": "2000-01-01"}],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/submissions/CIK0000320193.json"
        return httpx.Response(200, json=feed)

    adapter, http = make_adapter(settings, handler)
    with pytest.raises(UpstreamError, match="names that could not be read"):
        await call_adapter(adapter, "filings.history", {"identifier": "320193"})
    await http.close()


async def test_filings_history_without_older_files_is_not_found(settings) -> None:
    feed = {**SUBMISSIONS, "filings": {"recent": {}, "files": []}}
    adapter, http = make_adapter(settings, lambda request: httpx.Response(200, json=feed))
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "filings.history", {"identifier": "320193"})
    await http.close()


async def test_filings_history_rejects_malformed_older_file(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("-002.json"):
            return httpx.Response(200, json={"unexpected": []})
        return routes()(request)

    adapter, http = make_adapter(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "filings.history", {"identifier": "320193"})
    await http.close()


def test_history_options_reject_arbitrary_file_names() -> None:
    for name in ("../x.json", "CIK1-submissions-001.json", "other.json"):
        with pytest.raises(ValidationError):
            SECFilingsHistoryOptions.model_validate({"identifier": "AAPL", "file": name})


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("companies.search", {"query": "apple"}),
        (
            "financials.concept",
            {"cik": "320193", "concept": "AccountsPayableCurrent", "unit": "USD"},
        ),
        ("filings.history", {"identifier": "AAPL"}),
    ],
)
async def test_new_operations_require_contact_email(
    settings, capability: str, options: dict[str, str]
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={})

    adapter, http = make_adapter(settings, handler, contact=False)
    with pytest.raises(ProviderNotConfigured):
        await call_adapter(adapter, capability, options)
    await http.close()
    assert calls == []


async def test_new_operations_surface_upstream_failure(settings) -> None:
    adapter, http = make_adapter(settings, lambda request: httpx.Response(500))
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "companies.search", {"query": "apple"})
    await http.close()


def test_comparative_facts_keep_their_own_period_and_the_later_filings_year():
    from pergamon.sec_financials import observation_primitive, parse_concept

    facts = parse_concept(
        {
            "cik": 320193,
            "taxonomy": "us-gaap",
            "tag": "AccountsPayableCurrent",
            "units": {
                "USD": [
                    {
                        "end": "2023-09-30",
                        "val": 62611000000,
                        "accn": "0000320193-24-000123",
                        "fy": 2024,
                        "fp": "FY",
                        "form": "10-K",
                        "filed": "2024-11-01",
                    }
                ]
            },
        },
        cik="0000320193",
        taxonomy="us-gaap",
        concept="AccountsPayableCurrent",
        unit="USD",
    )
    fact = observation_primitive("sec", facts, facts.facts[0])
    assert fact.observed_at and fact.observed_at.year == 2023
    assert fact.dimensions["filing_fiscal_year"] == 2024
    assert fact.dimensions["filing_fiscal_period"] == "FY"
    assert "fiscal_year" not in fact.attributes


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"fields": ["cik", "name", "ticker"], "data": [[320193, "Apple Inc.", "AAPL"]]},
        {"0": {"cik": 320193, "symbol": "AAPL", "name": "Apple Inc."}},
        "<html><body>Request rate threshold exceeded</body></html>",
    ],
)
@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("companies.search", {"query": "apple"}),
        ("companies.get", {"identifier": "AAPL"}),
        ("companies.revenue", {"identifier": "AAPL"}),
        ("filings.search", {"identifier": "AAPL"}),
        ("filings.history", {"identifier": "AAPL"}),
    ],
)
async def test_changed_company_list_is_an_error(settings, capability, options, body) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/files/company_tickers.json"
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)

    adapter, http = make_adapter(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, capability, options)
    await http.close()


async def test_company_list_with_some_bad_entries_says_so(settings) -> None:
    body = {**TICKERS, "6": {"symbol": "ZZZ"}}
    adapter, http = make_adapter(settings, lambda request: httpx.Response(200, json=body))
    result = await call_adapter(adapter, "companies.search", {"query": "goog"})
    with pytest.raises(ResourceNotFound, match="1 entries in the list could not be read"):
        await call_adapter(adapter, "companies.get", {"identifier": "ZZZ"})
    await http.close()
    assert result.data["total"] == 1
    assert result.data["note"] == "1 entries in the SEC company list could not be read."


@pytest.mark.parametrize(
    "units",
    [
        {"USD": {"facts": []}},
        {"USD": [{"period": "2024-09-28", "value": 5}]},
        {"USD": [{"end": "2024-09-28", "val": 5, "form_name": "10-K"}]},
    ],
)
async def test_concept_with_changed_facts_is_an_error(settings, units) -> None:
    body = {**CONCEPT, "units": units}
    adapter, http = make_adapter(settings, lambda request: httpx.Response(200, json=body))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(
            adapter,
            "financials.concept",
            {
                "cik": "320193",
                "concept": "AccountsPayableCurrent",
                "unit": "USD",
                "form": "10-K",
            },
        )
    await http.close()


async def test_concept_with_an_empty_unit_or_unused_form_stays_empty(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    options = {"cik": "320193", "concept": "AccountsPayableCurrent"}
    empty = await call_adapter(adapter, "financials.concept", {**options, "unit": "EUR"})
    other = await call_adapter(
        adapter, "financials.concept", {**options, "unit": "USD", "form": "20-F"}
    )
    await http.close()
    assert empty.data["observations"] == [] and empty.data["total"] == 0
    assert other.data["observations"] == [] and other.data["unfiltered_total"] == 3


async def test_revenue_without_start_dates_is_an_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/submissions/" in request.url.path:
            return httpx.Response(200, json=SUBMISSIONS)
        if request.url.path.endswith("/Revenues.json"):
            fact = {"from": "2023-10-01", "end": "2024-09-28", "val": 5, "form": "10-K"}
            body = {**CONCEPT, "tag": "Revenues", "units": {"USD": [fact]}}
            return httpx.Response(200, json=body)
        return httpx.Response(404)

    adapter, http = make_adapter(settings, handler)
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(adapter, "companies.revenue", {"identifier": "320193"})
    await http.close()


async def test_revenue_that_was_never_reported_is_not_found(settings) -> None:
    adapter, http = make_adapter(settings, routes())
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "companies.revenue", {"identifier": "320193"})
    await http.close()


async def test_filings_history_without_a_file_list_is_an_error(settings) -> None:
    feed = {**SUBMISSIONS, "filings": {"recent": {}}}
    adapter, http = make_adapter(settings, lambda request: httpx.Response(200, json=feed))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(adapter, "filings.history", {"identifier": "320193"})
    await http.close()


async def test_filings_history_counts_what_it_left_out(settings) -> None:
    feed = {
        **SUBMISSIONS,
        "filings": {"recent": {}, "files": [*OLDER_FILES, {"file": "unknown"}]},
    }
    page = {**OLDER_PAGE_002, "accessionNumber": ["0001193125-09-153165", None, "x"]}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page if "-submissions-" in request.url.path else feed)

    adapter, http = make_adapter(settings, handler)
    result = await call_adapter(adapter, "filings.history", {"identifier": "320193"})
    await http.close()
    assert result.data["count"] == 2
    assert result.data["note"] == (
        "1 filings could not be read and were left out. "
        "1 older files have an unreadable name and are not listed."
    )
