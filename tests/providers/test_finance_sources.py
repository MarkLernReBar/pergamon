from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.finance_sources import (
    BLSAdapter,
    BLSSeriesOptions,
    CFPBAdapter,
    CFPBAggregationOptions,
    CFPBComplaintSearchOptions,
    FDICAdapter,
    FDICFinancialsOptions,
    FDICInstitutionSearchOptions,
    FrankfurterAdapter,
    FrankfurterRangeOptions,
    TreasuryDebtOptions,
    TreasuryFiscalDataAdapter,
    build_adapters,
)


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_fdic_search_builds_filters_and_normalizes(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/banks/institutions"
        assert request.url.params["filters"] == 'STALP:"NC" AND ACTIVE:1'
        assert request.url.params["search"] == 'NAME:"First Citizens"'
        assert request.url.params["sort_by"] == "ASSET"
        assert request.url.params["format"] == "json"
        return httpx.Response(
            200,
            json={
                "meta": {"total": 3},
                "data": [
                    {"data": {"CERT": 1, "NAME": "First Citizens of Sample", "ASSET": 5}},
                    {"data": {"CERT": 2, "NAME": "First Citizens of Elsewhere", "ASSET": 6}},
                    {
                        "data": {
                            "CERT": 11063,
                            "NAME": "First-Citizens Bank & Trust Company",
                            "CITY": "Raleigh",
                            "STALP": "NC",
                            "STNAME": "North Carolina",
                            "ASSET": 240758000,
                            "ACTIVE": 1,
                            "WEBADDR": "www.firstcitizens.com",
                            "NAMEHCR": "FIRST CITIZENS BANCSHARES INC",
                            "RSSDHCR": "1075612",
                            "BKCLASS": "N",
                        }
                    },
                ],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http),
        "institutions.search",
        {"name": "First Citizens", "state": "NC", "limit": 1},
    )
    await http.close()
    institution = result.data["institutions"][0]
    assert institution["cert"] == 11063
    assert institution["website"] == "https://www.firstcitizens.com"
    assert institution["asset_thousand_usd"] == 240758000
    assert result.data["total"] == 3
    assert result.page is not None and result.page.next_cursor == "1"
    assert result.primitives[0].identifiers == {
        "fdic_cert": "11063",
        "fdic_holding_company_rssd_id": "1075612",
    }
    assert institution["rssd_id"] is None
    assert institution["holding_company_rssd_id"] == "1075612"
    assert "STALP" in result.source_urls[0]


def _banks(*rows: dict) -> httpx.Response:
    body = {"meta": {"total": len(rows)}, "data": [{"data": row} for row in rows]}
    return httpx.Response(200, json=body)


async def test_fdic_filters_banks_by_their_staff(settings) -> None:
    """The staff is in the quarterly reports only, under the certificate number."""
    banks = [
        {"CERT": 1, "NAME": "Sample  Bank", "ASSET": 9, "REPDTE": "09/30/2026"},
        {"CERT": 2, "NAME": "Example Bank", "ASSET": 8, "REPDTE": "09/30/2026"},
        {"CERT": 3, "NAME": "Late Bank", "ASSET": 7, "REPDTE": "06/30/2026"},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/banks/institutions":
            return _banks(*banks)
        assert request.url.params["filters"] == "REPDTE:20260930 AND NUMEMP:[1000 TO 10000]"
        report = {"REPDTE": "20260930"}
        return _banks(
            {"CERT": 2, "NUMEMP": 4000, **report},
            {"CERT": 1, "NUMEMP": 1200, **report},
            {"CERT": 99, "NUMEMP": 5000, **report},
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http),
        "institutions.search",
        {"state": "TX", "min_employees": 1000, "max_employees": 10000, "sort_by": "EMPLOYEES"},
    )
    await http.close()
    assert [(one["name"], one["employees"]) for one in result.data["institutions"]] == [
        ("Example Bank", 4000),
        ("Sample Bank", 1200),
    ]
    assert result.data["institutions"][0]["employees_as_of"] == "2026-09-30"
    assert result.data["banks_without_the_newest_report"] == 1
    assert result.data["total"] == 2


async def test_fdic_joins_the_spellings_of_one_name(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/banks/financials":
            assert "CERT:(" in request.url.params["filters"]
            return _banks({"CERT": 1, "NUMEMP": 12, "REPDTE": "20260930"})
        name = request.url.params["search"]
        bank = {"ASSET": 1, "REPDTE": "09/30/2026"}
        if "&" in name:
            return _banks({"CERT": 1, "NAME": "Sample & Example Bank", **bank})
        return _banks({"CERT": 2, "NAME": "Sample and Example Bank", **bank})

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http), "institutions.search", {"name": "Sample and Example Bank"}
    )
    await http.close()
    rows = {one["cert"]: one for one in result.data["institutions"]}
    assert rows[1]["employees"] == 12 and rows[2]["employees"] is None
    assert {one["name_match"] for one in rows.values()} == {"same"}


async def test_fdic_institution_missing_raises_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["filters"] == "CERT:999999"
        return httpx.Response(200, json={"meta": {"total": 0}, "data": []})

    http = gateway(settings, handler)
    with pytest.raises(ResourceNotFound):
        await call_adapter(FDICAdapter(http), "institutions.get", {"cert": 999999})
    await http.close()


async def test_fdic_financials_normalizes_report_date_and_units(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["filters"] == "CERT:3510 AND REPDTE:20240331"
        return httpx.Response(
            200,
            json={
                "meta": {"total": 1},
                "data": [
                    {
                        "data": {
                            "CERT": 3510,
                            "REPDTE": "20240331",
                            "ASSET": 2550363000,
                            "DEP": 2048157000,
                            "NETINC": 6410000,
                            "LNLSNET": 1034335000,
                            "EQ": 237333000,
                        }
                    }
                ],
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http),
        "financials.get",
        {"cert": 3510, "report_date": "2024-03-31"},
    )
    await http.close()
    financials = result.data["financials"]
    assert financials["report_date"] == "2024-03-31"
    assert result.data["units"] == "thousand_usd"
    assert financials["total_assets_thousand_usd"] == 2550363000
    assert len(result.primitives) == 5
    assert all(
        o.value == financials[o.metric] and o.unit == "thousand_usd" for o in result.primitives
    )
    assert result.primitives[0].kind == "observation"


async def test_cfpb_search_never_returns_narratives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/data-research/consumer-complaints/search/api/v1/"
        assert request.url.params["company"] == "FIFTH THIRD FINANCIAL CORPORATION"
        assert request.url.params["date_received_min"] == "2024-01-01"
        assert request.url.params["date_received_max"] == "2024-01-31"
        assert request.url.params["size"] == "1"
        assert request.url.params["frm"] == "0"
        assert request.url.params["no_aggs"] == "true"
        return httpx.Response(
            200,
            json={
                "hits": {
                    "total": {"value": 136, "relation": "eq"},
                    "hits": [
                        {
                            "_source": {
                                "complaint_id": "8259358",
                                "date_received": "2024-01-31T21:37:40.000Z",
                                "company": "FIFTH THIRD FINANCIAL CORPORATION",
                                "product": "Checking or savings account",
                                "issue": "Managing an account",
                                "state": "OH",
                                "tags": None,
                                "complaint_what_happened": "free text must not leak",
                            }
                        }
                    ],
                }
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        CFPBAdapter(http),
        "complaints.search",
        {
            "company": "FIFTH THIRD FINANCIAL CORPORATION",
            "received_from": "2024-01-01",
            "received_to": "2024-01-31",
            "size": 1,
        },
    )
    await http.close()
    complaint = result.data["complaints"][0]
    assert complaint["complaint_id"] == "8259358"
    assert "complaint_what_happened" not in complaint
    assert "complaint_what_happened" not in json.dumps(result.data)
    assert result.data["narratives_included"] is False
    assert result.page is not None and result.page.next_cursor == "1"


async def test_cfpb_aggregate_reads_dimension_buckets(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["size"] == "0"
        assert request.url.params["no_aggs"] == "false"
        return httpx.Response(
            200,
            json={
                "hits": {"total": {"value": 1812}},
                "aggregations": {
                    "company": {
                        "company": {
                            "buckets": [
                                {"key": "Mr. Cooper Group Inc.", "doc_count": 185},
                                {"key": "WELLS FARGO & COMPANY", "doc_count": 133},
                            ]
                        }
                    }
                },
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        CFPBAdapter(http),
        "complaints.aggregate",
        {
            "dimension": "company",
            "product": "Mortgage",
            "received_from": "2024-01-01",
            "received_to": "2024-01-31",
        },
    )
    await http.close()
    assert [(row.title, row.value) for row in result.primitives] == [
        ("Mr. Cooper Group Inc.", 185),
        ("WELLS FARGO & COMPANY", 133),
    ]
    assert result.data["buckets"] == [
        {"key": "Mr. Cooper Group Inc.", "count": 185},
        {"key": "WELLS FARGO & COMPANY", "count": 133},
    ]
    assert result.data["total"] == 1812


async def test_treasury_debt_series_filters_and_paginates(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/services/api/fiscal_service/v2/accounting/od/debt_to_penny"
        assert request.url.params["filter"] == (
            "record_date:gte:2024-01-02,record_date:lte:2024-01-05"
        )
        assert request.url.params["page[size]"] == "2"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "record_date": "2024-01-02",
                        "debt_held_public_amt": "26966333707733.52",
                        "intragov_hold_amt": "7023793814333.31",
                        "tot_pub_debt_out_amt": "33990127522066.83",
                    }
                ],
                "meta": {"count": 1, "total-count": 4},
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        TreasuryFiscalDataAdapter(http),
        "debt_to_penny.series",
        {
            "start_date": "2024-01-02",
            "end_date": "2024-01-05",
            "page_size": 2,
        },
    )
    await http.close()
    assert result.data["records"][0]["total_public_debt_outstanding_usd"] == 33990127522066.83
    assert result.data["currency"] == "USD"
    assert result.page is not None and result.page.next_cursor == "2"
    assert result.primitives[0].kind == "observation"


async def test_treasury_exchange_rates_adds_country_filter(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == (
            "/services/api/fiscal_service/v1/accounting/od/rates_of_exchange"
        )
        assert "country:eq:Canada" in request.url.params["filter"]
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "record_date": "2024-03-31",
                        "effective_date": "2024-03-31",
                        "country": "Canada",
                        "currency": "Dollar",
                        "country_currency_desc": "Canada-Dollar",
                        "exchange_rate": "1.3575",
                    }
                ],
                "meta": {"count": 1, "total-count": 1},
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        TreasuryFiscalDataAdapter(http),
        "rates_of_exchange.series",
        {
            "start_date": "2024-01-01",
            "end_date": "2024-03-31",
            "country": "Canada",
        },
    )
    await http.close()
    assert result.data["records"][0]["exchange_rate"] == 1.3575
    assert result.data["rate_unit"] == "foreign currency units per U.S. dollar"


async def test_frankfurter_range_flattens_dated_pairs(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/2024-01-02..2024-01-05"
        assert request.url.params["base"] == "USD"
        assert request.url.params["symbols"] == "EUR,GBP"
        return httpx.Response(
            200,
            json={
                "amount": 1.0,
                "base": "USD",
                "start_date": "2024-01-02",
                "end_date": "2024-01-05",
                "rates": {
                    "2024-01-02": {"EUR": 0.91274, "GBP": 0.79085},
                    "2024-01-03": {"EUR": 0.91583, "GBP": 0.79192},
                },
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        FrankfurterAdapter(http),
        "rates.range",
        {
            "start_date": "2024-01-02",
            "end_date": "2024-01-05",
            "symbols": ["EUR", "GBP"],
        },
    )
    await http.close()
    assert result.data["count"] == 4
    assert result.data["observations"][0] == {
        "date": "2024-01-02",
        "currency": "EUR",
        "rate": 0.91274,
    }
    assert result.primitives[0].unit == "EUR per 1 USD"


async def test_frankfurter_currencies_list(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/currencies"
        return httpx.Response(200, json={"EUR": "Euro", "USD": "United States Dollar"})

    http = gateway(settings, handler)
    result = await call_adapter(FrankfurterAdapter(http), "currencies.list", {})
    await http.close()
    assert [p.identifiers["currency"] for p in result.primitives] == ["EUR", "USD"]
    assert result.data["currencies"]["EUR"] == "Euro"
    assert result.data["count"] == 2


async def test_bls_posts_series_ids_and_normalizes(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/publicAPI/v1/timeseries/data/"
        body = json.loads(request.content)
        assert body == {"seriesid": ["LNS14000000"], "startyear": "2024", "endyear": "2024"}
        return httpx.Response(
            200,
            json={
                "status": "REQUEST_SUCCEEDED",
                "message": [],
                "Results": {
                    "series": [
                        {
                            "seriesID": "LNS14000000",
                            "data": [
                                {
                                    "year": "2024",
                                    "period": "M12",
                                    "periodName": "December",
                                    "value": "4.1",
                                }
                            ],
                        }
                    ]
                },
            },
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        BLSAdapter(http),
        "series.observations",
        {"series_ids": ["LNS14000000"], "start_year": 2024, "end_year": 2024},
    )
    await http.close()
    assert result.data["total_observations"] == 1
    assert result.data["series"][0]["observations"][0]["value"] == 4.1
    assert result.primitives[0].metric == "LNS14000000"
    assert result.primitives[0].observed_at == datetime(2024, 12, 1, tzinfo=UTC)


async def test_bls_empty_series_is_an_error_not_an_empty_success(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": "REQUEST_SUCCEEDED",
                "message": ["Invalid Series for Series NOTREAL"],
                "Results": {"series": [{"seriesID": "NOTREAL", "data": []}]},
            },
        )

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError, match="Invalid Series"):
        await call_adapter(
            BLSAdapter(http),
            "series.observations",
            {"series_ids": ["NOTREAL"], "start_year": 2024, "end_year": 2024},
        )
    await http.close()


def test_option_models_reject_unbounded_or_unsafe_inputs() -> None:
    with pytest.raises(ValidationError):
        CFPBComplaintSearchOptions.model_validate(
            {
                "received_from": "2023-01-01",
                "received_to": "2024-12-31",
            }
        )
    with pytest.raises(ValidationError):
        CFPBComplaintSearchOptions.model_validate(
            {"received_from": "2024-02-01", "received_to": "2024-01-01"}
        )
    with pytest.raises(ValidationError):
        CFPBAggregationOptions.model_validate(
            {"dimension": "narrative", "received_from": "2024-01-01", "received_to": "2024-02-01"}
        )
    with pytest.raises(ValidationError):
        FDICInstitutionSearchOptions.model_validate({"name": 'First"; DROP'})
    with pytest.raises(ValidationError):
        FrankfurterRangeOptions.model_validate(
            {"start_date": "2024-01-01", "end_date": "2024-02-01", "symbols": ["EURO"]}
        )
    with pytest.raises(ValidationError):
        TreasuryDebtOptions.model_validate({"start_date": "2010-01-01", "end_date": "2024-01-01"})
    with pytest.raises(ValidationError):
        BLSSeriesOptions.model_validate(
            {"series_ids": ["LNS14000000"], "start_year": 2010, "end_year": 2024}
        )
    with pytest.raises(ValidationError):
        FDICFinancialsOptions.model_validate({"cert": 3510, "report_date": "1999-12-31"})


def test_build_adapters_exposes_five_providers(settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapters = build_adapters(http)
    assert {adapter.provider_id for adapter in adapters} == {
        "bls",
        "cfpb-complaints",
        "fdic-banks",
        "frankfurter",
        "treasury-fiscaldata",
    }


async def test_bank_and_parent_are_different_legal_entities(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        fields = request.url.params["fields"].split(",")
        assert "FED_RSSD" in fields and "RSSDHCR" in fields
        return httpx.Response(
            200,
            json={
                "meta": {"total": 1},
                "data": [
                    {
                        "data": {
                            "CERT": 3890,
                            "NAME": "Simmons Bank",
                            "FED_RSSD": "663245",
                            "RSSDHCR": "1094828",
                            "NAMEHCR": "SIMMONS FIRST NATIONAL CORP",
                            "CITY": "Pine Bluff",
                            "STALP": "AR",
                        }
                    }
                ],
            },
        )

    http = gateway(settings, handler)
    try:
        item = await call_adapter(FDICAdapter(http), "institutions.get", {"cert": 3890})
        assert item.primitives[0].identifiers["fdic_rssd_id"] == "663245"
        assert item.primitives[0].identifiers["fdic_holding_company_rssd_id"] == "1094828"
    finally:
        await http.close()


def test_published_dates_are_independent_of_host_timezone():
    from pergamon.providers.finance_sources import _iso_datetime

    assert _iso_datetime("2024-04-05") == datetime(2024, 4, 5, tzinfo=UTC)
    assert _iso_datetime("2024-04-04T19:00:00-05:00") == datetime(2024, 4, 5, tzinfo=UTC)


FDIC_ROW = {"CERT": 7, "NAME": "Sample Bank", "CITY": "Example", "STALP": "NC"}
FDIC_FINANCIALS = {"cert": 7, "report_date": "2024-03-31"}


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("institutions.search", {"name": "Sample"}),
        ("institutions.get", {"cert": 7}),
        ("financials.get", FDIC_FINANCIALS),
        ("locations.search", {"cert": 7}),
    ],
)
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"message": "moved"},
        {"meta": {"total": 0}},
        {"meta": {"total": 1}, "data": []},
        {"meta": {"total": 1}, "results": [{"data": FDIC_ROW}]},
        {"data": [{"data": FDIC_ROW}]},
        {"meta": {"total": 1}, "data": [{"attributes": FDIC_ROW}]},
        {"meta": {"total": 1}, "data": [{"data": {"certificate": 7, "bank": "Sample Bank"}}]},
        "<html><body>Please sign in</body></html>",
    ],
)
async def test_fdic_changed_answer_is_an_error(settings, capability, options, body) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(FDICAdapter(http), capability, options)
    await http.close()


async def test_fdic_financials_without_any_amount_is_an_error(settings) -> None:
    body = {"meta": {"total": 1}, "data": [{"data": {"CERT": 7, "TOTAL_ASSETS": 5}}]}
    http = gateway(settings, lambda request: httpx.Response(200, json=body))
    with pytest.raises(UpstreamError, match="not evidence"):
        await call_adapter(FDICAdapter(http), "financials.get", FDIC_FINANCIALS)
    await http.close()


async def test_fdic_true_empty_answers_stay_empty(settings) -> None:
    body = {"meta": {"total": 0}, "data": []}
    http = gateway(settings, lambda request: httpx.Response(200, json=body))
    adapter = FDICAdapter(http)
    banks = await call_adapter(adapter, "institutions.search", {"name": "Nothing Here"})
    offices = await call_adapter(adapter, "locations.search", {"cert": 7})
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "financials.get", FDIC_FINANCIALS)
    await http.close()
    assert banks.data["institutions"] == [] and banks.data["total"] == 0
    assert offices.data == {"locations": [], "count": 0, "total": 0}


async def test_fdic_page_past_the_end_stays_empty(settings) -> None:
    body = {"meta": {"total": 3}, "data": []}
    http = gateway(settings, lambda request: httpx.Response(200, json=body))
    result = await call_adapter(FDICAdapter(http), "locations.search", {"cert": 7, "offset": 3})
    await http.close()
    assert result.data["count"] == 0 and result.data["total"] == 3


async def test_fdic_keeps_good_rows_and_counts_the_rest(settings) -> None:
    body = {"meta": {"total": 2}, "data": [{"data": FDIC_ROW}, {"data": {"bank": "Other"}}]}
    http = gateway(settings, lambda request: httpx.Response(200, json=body))
    result = await call_adapter(FDICAdapter(http), "institutions.search", {"name": "Bank"})
    await http.close()
    assert [row["name"] for row in result.data["institutions"]] == ["Sample Bank"]
    assert result.data["note"].startswith("1 of 2 rows could not be read")
