from __future__ import annotations

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.finance_sources import FDICAdapter, FDICBranchDepositsOptions


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


def branch(uninum: int, cert: int, brnum: int, **extra: object) -> dict[str, object]:
    # Shape and values taken from a real api.fdic.gov/banks/sod response for MT, 2024.
    row: dict[str, object] = {
        "STALPBR": "MT",
        "ZIPBR": "59201",
        "UNINUMBR": uninum,
        "RSSDID": 685676,
        "NAMEBR": "Wolf Point Branch",
        "CNTYNAMB": "Roosevelt",
        "ADDRESBR": "111 3rd Ave S",
        "SIMS_LONGITUDE": -105.641433012505,
        "SIMS_LATITUDE": 48.090890980368,
        "YEAR": 2024,
        "BKMO": 0,
        "STCNTYBR": 30085,
        "DEPSUMBR": 111964,
        "NAMEFULL": "Opportunity Bank of Montana",
        "BRSERTYP": 11,
        "CERT": cert,
        "CITYBR": "Wolf Point",
        "BRNUM": brnum,
        "ID": f"2024_{cert}_{brnum}",
    }
    row.update(extra)
    return row


def payload(rows: list[dict[str, object]], total: int) -> dict[str, object]:
    return {"meta": {"total": total}, "data": [{"data": r, "score": 0} for r in rows], "totals": {}}


async def test_branch_deposits_builds_query_and_normalizes(settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json=payload(
                [
                    branch(271, 30182, 124),
                    branch(272, 342, 0, BKMO=1, DEPSUMBR=0, NAMEBR="Farmers State Bank"),
                    branch(273, 342, 1, DEPSUMBR=None, NAMEBR="Hamilton"),
                    branch(274, 2224, 3, NAMEHCR="Bridger Holdings", RSSDHCR=99),
                ],
                4,
            ),
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http), "deposits.branches", {"state": "mt", "year": 2024, "limit": 4}
    )
    await http.close()

    params = seen[0].url.params
    assert seen[0].url.path == "/banks/sod"
    assert params["filters"] == 'STALPBR:"MT" AND YEAR:2024'
    assert params["sort_by"] == "UNINUMBR" and params["sort_order"] == "ASC"
    assert params["limit"] == "4" and params["offset"] == "0"
    assert "DEPSUMBR" in params["fields"].split(",")

    data = result.data
    assert data["deposits_units"] == "thousand_usd"
    assert data["report_date"] == "2024-06-30"
    assert data["total"] == 4 and data["count"] == 4 and data["complete"] is True
    first = data["branches"][0]
    assert first["cert"] == 30182
    assert first["institution_name"] == "Opportunity Bank of Montana"
    assert first["address"] == "111 3rd Ave S" and first["zip"] == "59201"
    assert first["domestic_deposits_thousand_usd"] == 111964
    assert first["branch_unique_id"] == "271" and first["rssd_id"] == "685676"
    assert result.source_urls[0].startswith("https://api.fdic.gov/banks/sod?")
    assert result.page is not None and result.page.next_cursor is None


async def test_branch_deposits_place_carries_whole_record(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["limit"] == "1"
        return httpx.Response(200, json=payload([branch(271, 30182, 124)], 373))

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http), "deposits.branches", {"state": "MT", "year": 2024, "limit": 1}
    )
    await http.close()
    # verify_parity requires count == len(primitives); one Place per branch, no second row.
    assert result.data["count"] == len(result.primitives) == len(result.data["branches"]) == 1
    place = result.primitives[0]
    assert place.kind == "place"
    assert place.attributes == {
        "institution_name": "Opportunity Bank of Montana",
        "domestic_deposits_thousand_usd": 111964,
        "report_date": "2024-06-30",
        "year": 2024,
        "state": "MT",
        "deposits_units": "thousand_usd",
        "main_office": False,
    }
    assert place.place_type == "bank branch"
    assert place.address == "111 3rd Ave S, Wolf Point, MT, 59201"
    assert place.url == "https://banks.data.fdic.gov/bankfind-suite/bankfind/details/30182"
    assert place.identifiers == {
        "fdic_cert": "30182",
        "fdic_rssd_id": "685676",
        "fdic_branch_unique_id": "271",
        "fdic_branch_number": "124",
    }
    assert result.data["complete"] is False and result.page.next_cursor == "1"


async def test_branch_deposits_distinguishes_zero_absent_and_unknown_office(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        absent = branch(273, 342, 1, NAMEBR="Hamilton")
        del absent["DEPSUMBR"]
        unknown_office = branch(276, 342, 4)
        del unknown_office["BKMO"]
        return httpx.Response(
            200,
            json=payload(
                [
                    branch(272, 342, 0, BKMO=1, DEPSUMBR=0),
                    absent,
                    branch(274, 342, 2, DEPSUMBR=None),
                    branch(275, 342, 3, DEPSUMBR="not a number"),
                    unknown_office,
                ],
                5,
            ),
        )

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http), "deposits.branches", {"state": "MT", "year": 2024}
    )
    await http.close()

    assert [b["domestic_deposits_thousand_usd"] for b in result.data["branches"]] == [
        0,
        None,
        None,
        None,
        111964,
    ]
    places = result.primitives
    assert all(p.kind == "place" for p in places)
    assert len(places) == result.data["count"] == 5
    assert places[0].attributes["domestic_deposits_thousand_usd"] == 0
    assert places[0].attributes["report_date"] == "2024-06-30"
    assert places[0].attributes["deposits_units"] == "thousand_usd"
    assert places[0].place_type == "bank main office"
    for absent_place in places[1:4]:
        assert "domestic_deposits_thousand_usd" not in absent_place.attributes
        assert absent_place.attributes["report_date"] == "2024-06-30"
    # A missing BKMO is unknown, not an asserted branch.
    assert places[4].place_type is None and "main_office" not in places[4].attributes
    assert result.data["branches"][4]["main_office"] is None
    assert result.data["branches"][1]["main_office"] is False
    assert len({p.id for p in places}) == len(places)


async def test_branch_deposits_pages_with_total_and_never_claims_all(settings) -> None:
    pages = {
        "0": payload([branch(1, 10, 0), branch(2, 10, 1)], 5),
        "2": payload([branch(3, 11, 0), branch(4, 11, 1)], 5),
        "4": payload([branch(5, 12, 0)], 5),
    }
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        offset = request.url.params["offset"]
        seen.append(offset)
        return httpx.Response(200, json=pages[offset])

    http = gateway(settings, handler)
    adapter = FDICAdapter(http)
    first = await call_adapter(
        adapter, "deposits.branches", {"state": "MT", "year": 2024, "limit": 2}
    )
    assert first.data["complete"] is False
    assert "Partial: 2 of 5" in first.data["coverage"]
    assert first.page is not None and first.page.next_cursor == "2" and first.page.total == 5

    second = await call_adapter(
        adapter,
        "deposits.branches",
        {"state": "MT", "year": 2024, "limit": 2, "offset": int(first.page.next_cursor)},
    )
    assert second.data["complete"] is False
    assert second.page is not None and second.page.next_cursor == "4"

    last = await call_adapter(
        adapter,
        "deposits.branches",
        {"state": "MT", "year": 2024, "limit": 2, "offset": int(second.page.next_cursor)},
    )
    await http.close()
    # The final page is still not the whole set: only offset 0 with every row counts as complete.
    assert last.data["complete"] is False and last.page is not None
    assert last.page.next_cursor is None
    assert seen == ["0", "2", "4"]
    certs = [b["cert"] for r in (first, second, last) for b in r.data["branches"]]
    assert certs == [10, 10, 11, 11, 12]


async def test_branch_deposits_cert_filter_and_empty_result(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["filters"] == 'STALPBR:"MT" AND YEAR:2024 AND CERT:342'
        return httpx.Response(200, json=payload([], 0))

    http = gateway(settings, handler)
    result = await call_adapter(
        FDICAdapter(http), "deposits.branches", {"state": "MT", "year": 2024, "cert": 342}
    )
    await http.close()
    assert result.data["branches"] == [] and result.data["total"] == 0
    assert result.data["complete"] is True
    assert result.primitives == []


def _bad(row_change: dict[str, object] | None = None, drop: str | None = None):
    row = branch(1, 10, 0, **(row_change or {}))
    if drop:
        del row[drop]
    return payload([row], 1)


@pytest.mark.parametrize(
    "body",
    [
        {"meta": {}, "data": [{"data": branch(1, 10, 0)}]},
        {"meta": {"total": 9}, "data": []},
        {"meta": {"total": 2}, "data": [{"data": branch(1, 10, 0)}, "junk"]},
        {"meta": {"total": 2}, "data": [{"data": branch(1, 10, 0)}, {"data": {}}]},
        {"meta": {"total": 1}},
        _bad({"YEAR": 2023}),
        _bad({"STALPBR": "WY"}),
        _bad(drop="STALPBR"),
        _bad(drop="UNINUMBR"),
        _bad(drop="NAMEFULL"),
        _bad(drop="CERT"),
        payload([branch(1, 10, 0), branch(1, 10, 0)], 2),
    ],
)
async def test_branch_deposits_rejects_unpageable_or_lossy_responses(settings, body) -> None:
    http = gateway(settings, lambda request: httpx.Response(200, json=body))
    with pytest.raises(UpstreamError):
        await call_adapter(
            FDICAdapter(http), "deposits.branches", {"state": "MT", "year": 2024, "limit": 2}
        )
    await http.close()


async def test_branch_deposits_rejects_rows_for_another_cert_and_oversized_pages(settings) -> None:
    http = gateway(settings, lambda r: httpx.Response(200, json=payload([branch(1, 11, 0)], 1)))
    with pytest.raises(UpstreamError):
        await call_adapter(
            FDICAdapter(http), "deposits.branches", {"state": "MT", "year": 2024, "cert": 10}
        )
    await http.close()
    rows = [branch(1, 10, 0), branch(2, 10, 1)]
    http = gateway(settings, lambda r: httpx.Response(200, json=payload(rows, 2)))
    with pytest.raises(UpstreamError):
        await call_adapter(
            FDICAdapter(http), "deposits.branches", {"state": "MT", "year": 2024, "limit": 1}
        )
    await http.close()


async def test_branch_deposits_surfaces_upstream_failure(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(500, json={"error": "boom"}))
    with pytest.raises(UpstreamError):
        await call_adapter(FDICAdapter(http), "deposits.branches", {"state": "MT", "year": 2024})
    await http.close()


@pytest.mark.parametrize(
    "bad",
    [
        {"state": "Montana", "year": 2024},
        {"state": "MT", "year": 1993},
        {"state": "MT"},
        {"year": 2024},
        {"state": "MT", "year": 2024, "limit": 501},
        {"state": "MT", "year": 2024, "offset": -1},
        {"state": "MT", "year": 2024, "extra": 1},
        {"state": "MT", "year": 2024, "cert": 0},
    ],
)
def test_branch_deposits_options_reject_invalid_input(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        FDICBranchDepositsOptions.model_validate(bad)


def test_branch_deposits_year_has_no_upper_ceiling() -> None:
    assert FDICBranchDepositsOptions.model_validate({"state": "MT", "year": 2150}).year == 2150
