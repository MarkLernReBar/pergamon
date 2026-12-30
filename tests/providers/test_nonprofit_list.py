from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.nonprofit_list import OrganizationSearch, build_adapters

HEAD = (
    "EIN,NAME,ICO,STREET,CITY,STATE,ZIP,GROUP,SUBSECTION,AFFILIATION,CLASSIFICATION,RULING,"
    "DEDUCTIBILITY,FOUNDATION,ACTIVITY,ORGANIZATION,STATUS,TAX_PERIOD,ASSET_CD,INCOME_CD,"
    "FILING_REQ_CD,PF_FILING_REQ_CD,ACCT_PD,ASSET_AMT,INCOME_AMT,REVENUE_AMT,NTEE_CD,SORT_NAME"
)


def line(ein: str, name: str, **more: str) -> str:
    row = {
        "EIN": ein,
        "NAME": name,
        "ICO": "% PAT EXAMPLE",
        "STREET": "1 MAIN ST",
        "CITY": "COLUMBUS",
        "STATE": "OH",
        "ZIP": "43001-0000",
        "SUBSECTION": "03",
        "RULING": "199005",
        "FOUNDATION": "15",
        "TAX_PERIOD": "202512",
        "ASSET_AMT": "900",
        "INCOME_AMT": "800",
        "REVENUE_AMT": "700",
        "NTEE_CD": "L20",
        **more,
    }
    return ",".join(row.get(column, "") for column in HEAD.split(","))


FILE = "\n".join(
    [
        HEAD,
        line("001000001", "EXAMPLE HOMES INC", REVENUE_AMT="2000000", SORT_NAME="NORTH SIDE"),
        line("001000002", "EXAMPLE SHELTER", REVENUE_AMT="5000000", CITY="DAYTON"),
        line("001000003", "EXAMPLE POSTCARD CLUB", REVENUE_AMT="0", SUBSECTION="7", NTEE_CD=""),
        line("001000004", "EXAMPLE FUND", REVENUE_AMT="", FOUNDATION="04", RULING="202609"),
        line("001000005", "EXAMPLE ELSEWHERE", STATE="KY"),
    ]
)


async def search(settings: Settings, body: str = FILE, status: int = 200, **options: Any) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://www.irs.gov/pub/irs-soi/eo_oh.csv"
        headers = {"last-modified": "Mon, 07 Dec 2026 05:12:07 GMT"}
        return httpx.Response(status, text=body, headers=headers)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        adapter = build_adapters(settings, http)[0]
        return await call_adapter(adapter, "organizations.search", {"state": "oh", **options})
    finally:
        await http.close()


def names(result: Any) -> list[str]:
    return [row["name"] for row in result.data["organizations"]]


async def test_a_row_carries_its_figures_and_their_date(settings: Settings) -> None:
    result = await search(settings, city="columbus", min_revenue=1_000_000)
    (row,) = result.data["organizations"]
    assert row == {
        "name": "EXAMPLE HOMES INC",
        "second_name": "NORTH SIDE",
        "ein": "001000001",
        "address": "1 MAIN ST, COLUMBUS, OH 43001",
        "city": "COLUMBUS",
        "state": "OH",
        "revenue": 2_000_000,
        "assets": 900,
        "gross_receipts": 800,
        "figures_for_year_ending": "2025-12",
        "field_of_work": "housing",
        "activity_code": "L20",
        "kind": "charity",
        "tax_section": "501(c)(3)",
        "private_foundation": False,
        "exempt_since": "1990-05",
    }
    assert result.data["list_date"] == "2026-12-07"
    assert "2 that fit the other filters show zero or no revenue" in result.data["note"]
    assert "PAT EXAMPLE" not in result.model_dump_json()
    assert result.primitives[0].identifiers == {"ein": "001000001"}


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"field_of_work": "housing", "min_revenue": 1}, ["EXAMPLE SHELTER", "EXAMPLE HOMES INC"]),
        ({"max_revenue": 1000}, ["EXAMPLE POSTCARD CLUB"]),
        ({"kind": "social_club"}, ["EXAMPLE POSTCARD CLUB"]),
        ({"private_foundation": True}, ["EXAMPLE FUND"]),
        ({"exempt_since": "2026-09-15"}, ["EXAMPLE FUND"]),
        ({"name": "north example"}, ["EXAMPLE HOMES INC"]),
        ({"activity_code": "l2", "zip_prefix": "430", "city": "Dayton"}, ["EXAMPLE SHELTER"]),
        ({"name": "elsewhere"}, []),
    ],
)
async def test_filters(settings: Settings, options: dict[str, Any], expected: list[str]) -> None:
    assert names(await search(settings, **options)) == expected


async def test_paging(settings: Settings) -> None:
    result = await search(settings, limit=1, offset=1)
    assert names(result) == ["EXAMPLE HOMES INC"]
    assert (result.data["total"], result.page.next_cursor) == (4, "2")


@pytest.mark.parametrize("body", ["<html>Sorry</html>", HEAD, "EIN,NAME\n1,2"])
async def test_a_foreign_or_empty_file_is_an_error(settings: Settings, body: str) -> None:
    with pytest.raises(UpstreamError):
        await search(settings, body)


async def test_a_refusal_is_an_error(settings: Settings) -> None:
    with pytest.raises(UpstreamError):
        await search(settings, status=404)


@pytest.mark.parametrize(
    "options", [{}, {"state": "ZZ"}, {"state": "OH", "min_revenue": 5, "max_revenue": 1}]
)
def test_wrong_options(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        OrganizationSearch(**options)
