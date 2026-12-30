from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.primitives import Organization
from pergamon.providers.hospital_costs import CMSHospitalsAdapter, HospitalSearch

DATASET_2024 = "bcddce31-68ff-4475-9024-77f6eb3a1e96"
DATASET_2023 = "f08d4c46-c0e4-4bcb-a54a-c62c87d59251"
TOTAL = "Number of Beds + Total for all Subproviders"
HOSPITAL = "Number of Beds"
ADULTS = "Hospital Number of Beds For Adults & Peds"


def report(
    report_id: str,
    ccn: str,
    name: str,
    total: str,
    *,
    hospital: str | None = None,
    adults: str = "",
    state: str = "OR",
    begin: str = "2024-07-01",
    end: str = "2025-06-30",
    zip_code: str = "97301",
) -> dict[str, str]:
    """A synthetic row in the shape the CMS Data API returns for the requested columns."""
    return {
        "rpt_rec_num": report_id,
        "Provider CCN": ccn,
        "Hospital Name": name,
        "Street Address": "1 EXAMPLE WAY",
        "City": "SPRINGFIELD",
        "State Code": state,
        "Zip Code": zip_code,
        "County": "LANE",
        "CCN Facility Type": "STH",
        "Provider Type": "1",
        "Type of Control": "2",
        "Rural Versus Urban": "U",
        "Fiscal Year Begin Date": begin,
        "Fiscal Year End Date": end,
        TOTAL: total,
        HOSPITAL: total if hospital is None else hospital,
        ADULTS: adults,
    }


LARGE = [
    report("900001", "380051", "EXAMPLE REGIONAL HOSPITAL", "585", hospital="537", adults="450"),
    report("900002", "380009", "EXAMPLE UNIVERSITY HOSPITAL", "562", adults="417"),
    report("900003", "380004", "EXAMPLE ST. MARY MEDICAL CTR", "514", zip_code="97225-"),
]


def serve(
    rows: list[dict[str, str]],
    *,
    found: int | None = None,
    seen: list[httpx.Request] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path.endswith("/data/stats"):
            count = len(rows) if found is None else found
            return httpx.Response(200, json={"found_rows": count, "total_rows": 6109})
        return httpx.Response(200, json=rows)

    return handler


def gateway(settings, handler: Callable[[httpx.Request], httpx.Response]) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def search(settings, rows, options: dict[str, object], **served: object):
    seen: list[httpx.Request] = []
    http = gateway(settings, serve(rows, seen=seen, **served))
    try:
        result = await call_adapter(CMSHospitalsAdapter(http), "hospitals.search", options)
    finally:
        await http.close()
    return result, seen


async def test_oregon_over_300_beds_sends_documented_filter_sort_and_page(settings) -> None:
    result, seen = await search(
        settings, LARGE, {"state": "or", "min_beds": 300, "limit": 5, "bed_measure": "total"}
    )

    stats, data = seen
    assert stats.url.host == "data.cms.gov"
    assert stats.url.path == f"/data-api/v1/dataset/{DATASET_2024}/data/stats"
    assert data.url.path == f"/data-api/v1/dataset/{DATASET_2024}/data"
    params = dict(data.url.params)
    assert {k: v for k, v in params.items() if k.startswith("filter")} == {
        "filter[c0][condition][path]": "State Code",
        "filter[c0][condition][operator]": "=",
        "filter[c0][condition][value]": "OR",
        "filter[c1][condition][path]": TOTAL,
        "filter[c1][condition][operator]": ">=",
        "filter[c1][condition][value]": "300",
        "filter[c2][condition][path]": TOTAL,
        "filter[c2][condition][operator]": "<>",
        "filter[c2][condition][value]": "",
    }
    assert params["sort"] == f"-{TOTAL},rpt_rec_num"
    assert (params["size"], params["offset"]) == ("5", "0")
    assert TOTAL in params["column"].split(",") and "Provider CCN" in params["column"]
    assert {k: v for k, v in stats.url.params.items()} == {
        k: v for k, v in params.items() if k.startswith("filter")
    }

    first = result.data["records"][0]
    assert first["ccn"] == "380051"
    assert (first["beds"], first["beds_hospital"], first["beds_adults_peds"]) == (585, 537, 450)
    assert first["fiscal_year_begin"] == "2024-07-01"
    assert first["fiscal_year_end"] == "2025-06-30"
    assert first["period_days"] == 365
    assert first["address"] == "1 EXAMPLE WAY"
    assert first["url"].startswith(f"https://data.cms.gov/data-api/v1/dataset/{DATASET_2024}/data?")
    assert result.data["records"][2]["zip"] == "97225"
    assert result.data["release"] == "Hospital Provider Cost Report : 2024-01-02"
    assert result.data["fiscal_year_begins_between"] == ["2023-10-01", "2024-09-30"]
    assert "cannot establish licensed, staffed or open beds today" in result.data["limitations"]
    assert result.page is not None and result.page.total == 3 and result.page.next_cursor is None
    assert result.source_urls == [str(data.url), str(stats.url)]


async def test_each_report_is_one_self_contained_organization(settings) -> None:
    result, _ = await search(
        settings, LARGE, {"state": "OR", "min_beds": 300, "bed_measure": "total"}
    )

    organization = result.primitives[0]
    assert isinstance(organization, Organization)
    assert organization.id == "cms-hospitals:2024:900001"
    assert organization.name == "EXAMPLE REGIONAL HOSPITAL"
    assert organization.identifiers == {"ccn": "380051", "cost_report_id": "900001"}
    assert organization.headquarters == "1 EXAMPLE WAY, SPRINGFIELD, OR, 97301"
    assert organization.attributes["beds"] == 585
    assert organization.attributes["fiscal_year_end"] == "2025-06-30"
    assert organization.summary == "585 beds for the period 2024-07-01 to 2025-06-30"
    assert len(result.primitives) == len(result.data["records"]) == 3


async def test_follow_up_page_uses_offset_and_reports_the_next_cursor(settings) -> None:
    rows = LARGE[:2]
    first, seen = await search(
        settings,
        rows,
        {"state": "OR", "min_beds": 300, "bed_measure": "total", "limit": 2},
        found=3,
    )
    assert first.page is not None and first.page.next_cursor == "2" and first.page.total == 3
    assert dict(seen[1].url.params)["offset"] == "0"

    last, seen = await search(
        settings,
        LARGE[2:],
        {"state": "OR", "min_beds": 300, "bed_measure": "total", "limit": 2, "offset": 2},
        found=3,
    )
    assert dict(seen[1].url.params)["offset"] == "2"
    assert [r["ccn"] for r in last.data["records"]] == ["380004"]
    assert last.page is not None and last.page.next_cursor is None


async def test_without_min_beds_lists_state_in_ccn_order_and_keeps_unreported_beds(
    settings,
) -> None:
    rows = [report("900004", "380002", "EXAMPLE CHILDREN'S HOSPITAL", ""), LARGE[0]]
    result, seen = await search(settings, rows, {"state": "OR", "limit": 2}, found=61)

    params = dict(seen[1].url.params)
    assert params["sort"] == "Provider CCN,rpt_rec_num"
    assert [k for k in params if k.startswith("filter")] == [
        "filter[c0][condition][path]",
        "filter[c0][condition][operator]",
        "filter[c0][condition][value]",
    ]
    assert result.data["records"][0]["beds"] is None
    assert (
        result.primitives[0].summary == "Not reported: beds for the period 2024-07-01 to 2025-06-30"
    )
    assert result.page is not None and result.page.next_cursor == "2"


async def test_bed_measure_and_report_year_select_column_and_dataset(settings) -> None:
    rows = [
        report(
            "800001",
            "380051",
            "EXAMPLE REGIONAL HOSPITAL",
            "585",
            hospital="537",
            begin="2022-10-01",
            end="2023-09-30",
        )
    ]
    result, seen = await search(
        settings,
        rows,
        {"state": "OR", "min_beds": 500, "bed_measure": "hospital", "report_year": 2023},
    )

    data = seen[1]
    assert f"/dataset/{DATASET_2023}/data" in data.url.path
    assert dict(data.url.params)["filter[c1][condition][path]"] == HOSPITAL
    assert dict(data.url.params)["sort"] == f"-{HOSPITAL},rpt_rec_num"
    assert result.data["records"][0]["beds"] == 537
    assert result.data["bed_source"] == "Worksheet S-3 Part I line 14"
    assert result.data["fiscal_year_begins_between"] == ["2022-10-01", "2023-09-30"]
    assert "A newer release (2024) exists" in result.data["limitations"]


async def test_a_named_hospital_with_most_beds_in_a_nursing_home(settings) -> None:
    row = report("900009", "380077", "EXAMPLE-LAKE HOSPITAL", "340", hospital="8")
    result, seen = await search(settings, [row], {"state": "Oregon", "name": "Example-Lake"})

    params = dict(seen[1].url.params)
    assert [params[f"filter[c{n}][condition][value]"] for n in (1, 2)] == ["EXAMPLE", "LAKE"]
    assert params["filter[c1][condition][operator]"] == "CONTAINS"
    record = result.data["records"][0]
    assert (record["beds"], record["beds_total"], record["beds_outside_hospital"]) == (8, 340, 332)
    assert "outside the hospital itself" in record["bed_note"]
    assert "cms-provider-metrics" in result.data["limitations"]

    with pytest.raises(UpstreamError, match="name filter"):
        await search(settings, LARGE, {"state": "OR", "name": "lake"})


async def test_no_matching_reports_is_an_empty_result_not_an_error(settings) -> None:
    result, _ = await search(settings, [], {"state": "VT", "min_beds": 5000})
    assert result.data["records"] == [] and result.data["total"] == 0
    assert result.page is not None and result.page.next_cursor is None


@pytest.mark.parametrize(
    "options",
    [
        {"state": "Oregonia"},
        {"state": "OR", "name": "St. A"},
        {"state": "OR", "min_beds": 0},
        {"state": "OR", "report_year": 2019},
        {"state": "OR", "bed_measure": "licensed"},
        {"state": "OR", "limit": 101},
        {"state": "OR", "dataset": "other"},
        {},
    ],
)
def test_invalid_options_are_rejected_before_any_request(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        HospitalSearch.model_validate(options)


@pytest.mark.parametrize(
    ("rows", "found", "options", "message"),
    [
        ([report("1", "380051", "A", "585", state="WA")], None, {}, "outside state OR"),
        (
            [report("1", "380051", "A", "585", begin="2022-07-01", end="2023-06-30")],
            None,
            {},
            "outside the 2024 release",
        ),
        ([report("1", "380051", "A", "")], None, {"min_beds": 300}, "breaks the bed filter"),
        ([report("1", "380051", "A", "250")], None, {"min_beds": 300}, "breaks the bed filter"),
        (
            [report("1", "380051", "A", "300"), report("2", "380009", "B", "500")],
            None,
            {"min_beds": 300},
            "breaks the bed filter or order",
        ),
        (
            [report("2", "380009", "A", "25"), report("1", "380051", "B", "25")],
            None,
            {"min_beds": 1},
            "breaks the bed filter or order",
        ),
        ([report("1", "380051", "A", "585")] * 2, None, {}, "twice in one page"),
        ([report("1", "380051", "A", "585")], 5, {"limit": 2}, "short page"),
        ([report("1", "380051", "A", "585")], 0, {}, "more cost reports"),
        ([report("1", "38005", "A", "585")], None, {}, "Invalid CMS hospital cost report"),
        ([report("1", "380051", "A", "about 585")], None, {}, "Invalid CMS hospital cost report"),
    ],
)
async def test_contradictory_upstream_rows_fail_instead_of_returning_wrong_facilities(
    settings, rows, found, options, message
) -> None:
    http = gateway(settings, serve(rows, found=found))
    with pytest.raises(UpstreamError, match=message):
        await call_adapter(
            CMSHospitalsAdapter(http), "hospitals.search", {"state": "OR", **options}
        )
    await http.close()


async def test_non_list_payload_and_upstream_failures_are_reported(
    settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []

    async def record_delay(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr("pergamon.http.asyncio.sleep", record_delay)

    def not_a_list(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/stats"):
            return httpx.Response(200, json={"found_rows": 1, "total_rows": 1})
        return httpx.Response(200, json={"errors": [{"title": "Request not found"}]})

    http = gateway(settings, not_a_list)
    with pytest.raises(UpstreamError, match="was not a list"):
        await call_adapter(CMSHospitalsAdapter(http), "hospitals.search", {"state": "OR"})
    await http.close()

    http = gateway(settings, lambda request: httpx.Response(429, headers={"Retry-After": "7"}))
    with pytest.raises(UpstreamRateLimited):
        await call_adapter(CMSHospitalsAdapter(http), "hospitals.search", {"state": "OR"})
    await http.close()

    assert any(seconds >= 7 for seconds in waits)
    http = gateway(settings, lambda request: httpx.Response(503, text="maintenance"))
    with pytest.raises(UpstreamError):
        await call_adapter(CMSHospitalsAdapter(http), "hospitals.search", {"state": "OR"})
    await http.close()


async def test_descriptor_declares_source_terms_and_the_one_capability(settings) -> None:
    http = gateway(settings, serve([]))
    descriptor = CMSHospitalsAdapter(http).descriptor
    await http.close()
    assert descriptor.id == "cms-hospitals"
    assert descriptor.homepage == (
        "https://data.cms.gov/provider-compliance/cost-reports/hospital-provider-cost-report"
    )
    assert descriptor.license and descriptor.attribution
    assert [c.id for c in descriptor.capabilities] == [
        "hospitals.search",
        "access_agreements.search",
    ]
