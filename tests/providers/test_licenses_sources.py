from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.cache import MemoryCache
from pergamon.contracts import ExecuteRequest
from pergamon.errors import UpstreamError
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import licenses_sources
from pergamon.providers.licenses_sources import (
    BusinessesSearchOptions,
    BusinessLicensesAdapter,
    build_adapters,
)
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research

CHICAGO_ROW = {
    "license_id": "3070083",
    "account_number": "8970",
    "legal_name": "COMPASS GROUP USA, INC.",
    "doing_business_as_name": "STARBUCKS",
    "address": "320 E SUPERIOR ST 1ST",
    "city": "CHICAGO",
    "state": "IL",
    "zip_code": "60611",
    "license_description": "Retail Food Establishment",
    "license_status": "AAI",
    "license_start_date": "2026-04-16T00:00:00.000",
}

SEATTLE_ROW = {
    "city_account_number": "0007748490686809",
    "business_legal_name": "ADAEPT LLC",
    "trade_name": "ADAEPT",
    "ownership_type": "LLC - Multi Member",
    "naics_code": "311920",
    "naics_description": "Coffee and Tea Manufacturing",
    "license_start_date": "20230417",
    "street_address": "4528 33RD AVE S",
    "city": "SEATTLE",
    "state": "WA",
    "zip": "98118-1602",
}

AUSTIN_ROWS = [
    {
        "facility_id": "10642547",
        "restaurant_name": "Bush's Chicken",
        "address": "9815  BRODIE  LN AUSTIN, TX 78748",
        "zip_code": "78748",
        "inspection_date": "2025-05-01T00:00:00.000",
        "process_description": "Routine Inspection",
        "inspectionid": "1504897",
    },
    {
        "facility_id": "10642547",
        "restaurant_name": "Bush's Chicken",
        "address": "9815  BRODIE  LN AUSTIN, TX 78748",
        "zip_code": "78748",
        "inspection_date": "2026-11-06T00:00:00.000",
        "process_description": "Follow-up Inspection",
        "inspectionid": "1532636",
    },
]


def _gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_chicago_search_builds_records_and_primitives(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.cityofchicago.org"
        assert request.url.path == "/resource/r5kz-chrr.json"
        params = request.url.params
        assert "doing_business_as_name" in params["$select"]
        assert "upper(doing_business_as_name)" in params["$where"]
        assert "upper(legal_name)" in params["$where"]
        assert "like '%STARBUCK%'" in params["$where"]
        assert params["$order"] == "(license_status = 'AAI') desc, :id"
        return httpx.Response(200, json=[CHICAGO_ROW])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "chicago", "query": "Starbuck", "limit": 3},
    )
    await http.close()

    assert result.data["count"] == len(result.primitives) == 1
    record = result.data["records"][0]
    assert record["name"] == "STARBUCKS"
    assert record["legal_name"] == "COMPASS GROUP USA, INC."
    assert record["status"] == "AAI"
    assert record["registration_date"] == "2026-04-16"
    assert record["location"] == "CHICAGO, IL, 60611"
    assert record["industry"] == "Retail Food Establishment"
    assert record["record_url"] == "https://data.cityofchicago.org/resource/r5kz-chrr"
    primitive = result.primitives[0]
    assert primitive.identifiers["license_id"] == "3070083"
    assert primitive.identifiers["account_number"] == "8970"
    assert primitive.attributes["status"] == "AAI"
    assert primitive.jurisdiction == "Chicago, Illinois"
    assert result.license == "City of Chicago Data Portal terms of use"
    assert result.attribution == "City of Chicago"


async def test_seattle_composite_id_and_legal_form(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "cos-data.seattle.gov"
        assert "upper(trade_name)" in request.url.params["$where"]
        assert "naics_description" in request.url.params["$select"]
        return httpx.Response(200, json=[SEATTLE_ROW])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "seattle", "query": "Adaept, L.L.C."},
    )
    await http.close()

    record = result.data["records"][0]
    assert record["id"] == "0007748490686809:4528 33RD AVE S"
    assert record["legal_form"] == "LLC - Multi Member"
    assert result.primitives[0].identifiers["naics_code"] == "311920"


async def test_austin_keeps_latest_inspection_per_facility(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=AUSTIN_ROWS))
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "austin", "query": "Chicken"},
    )
    await http.close()

    assert result.data["count"] == len(result.primitives) == 1
    record = result.data["records"][0]
    assert record["id"] == "10642547"
    assert record["identifiers"]["inspection_id"] == "1532636"


async def test_industry_filter_narrows_where(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params["$where"]
        assert "primary_naics_description" in where
        assert "like upper('%restaurant%')" in where
        return httpx.Response(200, json=[])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "los-angeles", "query": "Coffee", "industry": "restaurant"},
    )
    await http.close()
    assert result.data["count"] == 0


async def test_industry_rejected_where_unsupported(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    with pytest.raises(ValidationError, match="does not support an industry filter"):
        await call_adapter(
            BusinessLicensesAdapter(http),
            "businesses.search",
            {"site": "colorado", "query": "Brewing", "industry": "Brewery"},
        )
    await http.close()


async def test_like_wildcards_and_quotes_are_sanitized(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        where = request.url.params["$where"]
        assert "like '%FFEINCY%'" in where
        assert "_" not in where.replace("business_name", "").replace("dba_trade_name", "").replace(
            "license_status", ""
        )
        return httpx.Response(200, json=[])

    http = _gateway(settings, handler)
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "new-york", "query": "co_ffeincy%'\""},
    )
    await http.close()
    assert result.data["count"] == 0


async def test_empty_result_has_no_cursor(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    result = await call_adapter(
        BusinessLicensesAdapter(http), "businesses.search", {"site": "washington", "query": "zzz"}
    )
    await http.close()
    assert result.data["records"] == []
    assert result.page is not None and result.page.next_cursor is None
    assert result.page.total == 0


async def test_full_page_advances_offset_cursor(settings) -> None:
    rows = [
        SEATTLE_ROW | {"city_account_number": str(number), "trade_name": name}
        for number, name in enumerate(("ADAEPT CAFES", "Other", "ADAEPT", "ADAEPT INC"))
    ]
    http = _gateway(settings, lambda request: httpx.Response(200, json=rows))
    result = await call_adapter(
        BusinessLicensesAdapter(http),
        "businesses.search",
        {"site": "seattle", "query": "Adaept", "limit": 1, "offset": 1},
    )
    await http.close()
    assert result.page is not None and result.page.next_cursor == "2"
    # The second row fits by its legal name.
    assert result.page.total == 4
    assert result.data["records"][0]["name_match"] == "same_but_ending_or_short_form"


async def test_upstream_error_is_raised(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(500, json={"error": True}))
    with pytest.raises(UpstreamError):
        await call_adapter(
            BusinessLicensesAdapter(http), "businesses.search", {"site": "chicago", "query": "x"}
        )
    await http.close()


async def test_non_array_payload_is_rejected(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={"error": "boom"}))
    with pytest.raises(UpstreamError, match="array"):
        await call_adapter(
            BusinessLicensesAdapter(http), "businesses.search", {"site": "chicago", "query": "x"}
        )
    await http.close()


async def test_query_without_searchable_characters_is_rejected(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    with pytest.raises(ValidationError, match="no searchable characters"):
        await call_adapter(
            BusinessLicensesAdapter(http), "businesses.search", {"site": "chicago", "query": "___%"}
        )
    await http.close()


def test_options_validation() -> None:
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="portland", query="coffee")
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="coffee", limit=500)
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="coffee", unknown="x")
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="coffee\n")
    with pytest.raises(ValidationError):
        BusinessesSearchOptions(site="chicago", query="")


async def test_build_adapters_exposes_shared_capability(settings) -> None:
    http = _gateway(settings, lambda request: httpx.Response(200, json={}))
    adapters = build_adapters(http)
    await http.close()
    assert [adapter.provider_id for adapter in adapters] == ["business-licenses"]
    adapter = adapters[0]
    capability_ids = [capability.id for capability in adapter.descriptor.capabilities]
    assert capability_ids == [
        "businesses.search",
        "contractors.washington",
        "contractors.permits",
        "pest_control_licenses.search",
    ]
    assert adapter.primitive_capabilities() == set(capability_ids)
    assert (
        adapter.capability("businesses.search")
        .input_model.model_validate({"site": "chicago", "query": "x"})
        .site
        == "chicago"
    )


async def test_austin_rows_without_a_facility_are_not_an_empty_answer(settings) -> None:
    rows = [{key: value for key, value in AUSTIN_ROWS[0].items() if key != "facility_id"}]
    options = {"site": "austin", "query": "Chicken"}
    http = _gateway(settings, lambda request: httpx.Response(200, json=rows))
    with pytest.raises(UpstreamError, match="Missing establishment identifier"):
        await call_adapter(BusinessLicensesAdapter(http), "businesses.search", options)
    await http.close()

    http = _gateway(settings, lambda request: httpx.Response(200, json=[]))
    result = await call_adapter(BusinessLicensesAdapter(http), "businesses.search", options)
    await http.close()
    assert result.data["records"] == []


# What a status and a last day say


async def _through_the_gateway(settings, rows, **options):
    """The full rows and the short record of one search, from the portal with these rows."""

    def handler(request: httpx.Request) -> httpx.Response:
        columns = request.url.params["$select"].split(",")
        sent = [{key: value for key, value in row.items() if key in columns} for row in rows]
        return httpx.Response(200, json=sent)

    http = _gateway(settings, handler)
    registry = ProviderRegistry(build_adapters(http))
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    call = {"provider": "business-licenses", "capability": "businesses.search"}
    try:
        whole = await gateway.execute(ExecuteRequest(**call, options=options), request_id="test")
        request = RecordsRequest(calls=[RecordCall(**call, options=options)], limit=20)
        short = await Research(registry, gateway, 10).read(request, "test")
    finally:
        await http.close()
    return whole, short.sources[0]


def _term(license_id: str, status: str, first: str, last: str, **more: str) -> dict[str, str]:
    return CHICAGO_ROW | {
        "license_id": license_id,
        "license_number": "5550001",
        "site_number": "2",
        "legal_name": "EXAMPLE FUEL, INC.",
        "doing_business_as_name": "EXAMPLE FUEL",
        "license_status": status,
        "license_start_date": f"{first}T00:00:00.000",
        "expiration_date": f"{last}T00:00:00.000",
        **more,
    }


async def test_x7_an_issued_chicago_license_can_have_ended(settings) -> None:
    """AAI says that a license was issued. The two terms that would still run were revoked."""
    revoked = {"license_status_change_date": "2026-09-11T00:00:00.000"}
    rows = [
        _term("9001", "AAI", "2022-06-16", "2024-06-15"),
        _term("9002", "AAI", "2024-06-16", "2026-06-15"),
        _term("9003", "REV", "2025-06-16", "2099-06-15", **revoked),
        _term("9004", "REV", "2025-06-16", "2099-06-15", license_number="5550002", **revoked),
        _term("9005", "AAC", "2025-06-16", "2099-06-15", doing_business_as_name="OTHER"),
    ]
    whole, short = await _through_the_gateway(settings, rows, site="chicago", query="Example Fuel")
    assert [row["id"] for row in whole.data["records"]] == ["9001", "9002"]
    first = whole.data["records"][0]
    assert (first["status"], first["license_status"]) == ("AAI", "AAI")
    assert first["status_label"] == "The license was issued."
    assert (first["effective_date"], first["expiration_date"]) == ("2022-06-16", "2024-06-15")
    assert first["in_force"] is False
    # The last row fits by its legal name, so it counts too.
    assert whole.data["left_out_by_status"] == {"REV": 2, "AAC": 1}
    assert whole.data["past_last_day_in_total"] == whole.data["total"] == 2
    assert whole.data["status_meanings"]["REV"] == "The license was revoked."
    note = whole.data["note"]
    assert "Only active licenses" not in note
    assert "3 more that fit have another status and are left out: 2 REV, 1 AAC" in note
    assert "2 of the 2 rows that fit are past expiration_date" in note
    assert "past expiration_date" in short.limitations and "2 REV" in short.limitations
    facts = short.records[0].facts
    assert facts["expiration_date"] == "2024-06-15" and facts["status"] == "AAI"
    assert whole.primitives[0].attributes["name_match"] == "same"

    every, _ = await _through_the_gateway(
        settings, rows, site="chicago", query="Example Fuel", any_status=True
    )
    found = {row["id"]: row for row in every.data["records"]}
    assert len(found) == every.data["total"] == 5
    assert found["9003"]["in_force"] is False
    assert found["9003"]["status_changed_on"] == "2026-09-11"
    assert "another status" not in every.data["note"]


async def test_x2_each_chicago_row_is_one_term_of_a_license(settings) -> None:
    """Terms of one license share its number. The old field keeps the ID of the term."""
    rows = [
        _term("9001", "AAI", "2022-06-16", "2024-06-15"),
        _term("9002", "AAI", "2025-06-16", "2099-06-15"),
        _term("9003", "AAI", "2098-06-16", "2099-06-15"),
    ]
    whole, _ = await _through_the_gateway(settings, rows, site="chicago", query="Example Fuel")
    records = whole.data["records"]
    # The term that runs comes first among equally near names.
    assert [row["registration_number"] for row in records] == ["9002", "9001", "9003"]
    assert [row["in_force"] for row in records] == [True, False, False]
    assert {row["license_number"] for row in records} == {"5550001"}
    assert records[0]["identifiers"] == {
        "license_id": "9002",
        "license_number": "5550001",
        "site_number": "2",
        "account_number": "8970",
    }
    assert "one term of a license and not one business" in whole.data["note"]


NEW_YORK_ROW = {
    "license_nbr": "5550001-DCWP",
    "business_unique_id": "BA-5550001",
    "business_name": "EXAMPLE FUEL LLC",
    "business_category": "Example Dealer",
    "license_type": "Premises",
    "license_creation_date": "2015-02-01T00:00:00.000",
}


async def test_x7_new_york_tells_the_licenses_that_are_not_active(settings) -> None:
    def license_of(number: int, status: str, last: str) -> dict[str, str]:
        return NEW_YORK_ROW | {
            "license_nbr": f"555000{number}-DCWP",
            "license_status": status,
            "lic_expir_dd": f"{last}T00:00:00.000",
        }

    rows = [
        license_of(1, "Active", "2025-02-28"),
        license_of(2, "Active", "2099-02-28"),
        license_of(3, "Ready for Renewal", "2099-02-28"),
        license_of(4, "Expired", "2021-02-28"),
    ]
    whole, _ = await _through_the_gateway(settings, rows, site="new-york", query="Example Fuel")
    assert [row["in_force"] for row in whole.data["records"]] == [True, False]
    assert whole.data["left_out_by_status"] == {"Ready for Renewal": 1, "Expired": 1}
    assert "runs until its expiration_date" in whole.data["note"]
    every, _ = await _through_the_gateway(
        settings, rows, site="new-york", query="Example Fuel", any_status=True
    )
    states = {row["status"]: row.get("in_force") for row in every.data["records"][::-1]}
    assert states == {"Active": True, "Ready for Renewal": True, "Expired": False}


async def test_x7_colorado_standing_is_not_a_license(settings) -> None:
    def company(number: int, status: str) -> dict[str, str]:
        return {
            "entityid": f"2000{number}",
            "entityname": "Example Fuel LLC",
            "entitystatus": status,
            "entityformdate": "2001-02-03T00:00:00.000",
        }

    rows = [company(1, "Good Standing"), company(2, "Delinquent"), company(3, "Delinquent")]
    whole, _ = await _through_the_gateway(settings, rows, site="colorado", query="Example Fuel")
    [row] = whole.data["records"]
    assert row["status"] == "Good Standing"
    assert "in_force" not in row and "license_status" not in row
    assert whole.data["left_out_by_status"] == {"Delinquent": 2}
    assert "companies in the state register and not licenses" in whole.data["note"]


@pytest.mark.parametrize(
    ("site", "row", "expected"),
    [
        (
            "delaware",
            {
                "license_number": "2020555001",
                "business_name": "EXAMPLE FUEL LLC",
                "current_license_valid_from": "2023-01-01T00:00:00.000",
                "current_license_valid_to": "2023-12-31T00:00:00.000",
            },
            {
                "license_number": "2020555001",
                "expiration_date": "2023-12-31",
                "in_force": False,
            },
        ),
        (
            "los-angeles",
            {
                "location_account": "0005550001-0001-1",
                "business_name": "EXAMPLE FUEL LLC",
                "location_end_date": "2024-05-01T00:00:00.000",
            },
            {"location_end_date": "2024-05-01", "in_force": False},
        ),
        (
            "calgary",
            {
                "getbusid": "BL555001",
                "tradename": "EXAMPLE FUEL LTD",
                "jobstatusdesc": "Licensed",
            },
            {"license_status": "Licensed", "in_force": None, "expiration_date": None},
        ),
        (
            "seattle",
            SEATTLE_ROW | {"trade_name": "EXAMPLE FUEL LLC"},
            {"license_status": None, "in_force": None, "expiration_date": None},
        ),
        (
            "washington",
            {"ubi": "600555001", "businessname": "EXAMPLE FUEL LLC"},
            {"license_status": None, "in_force": None, "expiration_date": None},
        ),
        (
            "austin",
            AUSTIN_ROWS[1] | {"restaurant_name": "Example Fuel"},
            {"last_inspected_on": "2026-11-06", "in_force": None},
        ),
    ],
)
async def test_x7_every_site_says_what_it_knows_of_the_term(settings, site, row, expected) -> None:
    """A register without a status or a last day leaves the question open."""
    whole, short = await _through_the_gateway(settings, [row], site=site, query="Example Fuel")
    [record] = whole.data["records"]
    assert {name: record.get(name) for name in expected} == expected
    attributes = whole.primitives[0].attributes
    assert {name: attributes.get(name) for name in expected} == expected
    assert "left_out_by_status" not in whole.data
    [spec] = [one for one in licenses_sources._SITES if one.key == site]
    assert spec.note in whole.data["note"] and spec.note in short.limitations


async def test_other_statuses_do_not_push_out_the_ones_asked_for(settings, monkeypatch) -> None:
    """The portal sends the status asked for first, so a cut list still holds all of them."""
    monkeypatch.setattr(licenses_sources, "_MOST_NAMES", 3)
    issued = [_term(f"900{n}", "AAI", "2025-06-16", "2099-06-15") for n in range(3)]
    cancelled = _term("9009", "AAC", "2025-06-16", "2099-06-15")
    options = {"site": "chicago", "query": "Example Fuel"}
    whole, _ = await _through_the_gateway(settings, [*issued[:2], cancelled], **options)
    assert whole.data["total"] == 2 and "At least 1 more" in whole.data["note"]
    whole, _ = await _through_the_gateway(settings, issued, **options)
    assert whole.data["total"] is None and "Add a word" in whole.data["note"]
