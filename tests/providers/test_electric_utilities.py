"""Electric utilities from the yearly EIA-861 workbooks."""

from __future__ import annotations

import io
import zipfile
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from openpyxl import Workbook
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import electric_utilities
from pergamon.providers.electric_utilities import ElectricUtilitiesAdapter

WHO = ["Data Year", "Utility Number", "Utility Name"]
SALES = [
    [None, None, None, None, None, None, "RESIDENTIAL"],
    [*WHO, "Part", "State", "Ownership", *["Thousand Dollars", "Megawatthours", "Count"] * 5],
]


def sale(number: int, name: str, part: str, state: str, own: str, *total: Any) -> list[Any]:
    return [2025, number, name, part, state, own, *["."] * 12, *total]


def book(sheets: dict[str, list[list[Any]]]) -> bytes:
    made = Workbook()
    made.remove(made.active)
    for title, rows in sheets.items():
        page = made.create_sheet(title)
        for row in rows:
            page.append(row)
    packed = io.BytesIO()
    made.save(packed)
    return packed.getvalue()


def archive(year: int = 2025) -> bytes:
    peaks = [*WHO, "State", "Ownership Type", "Summer Peak Demand", "Winter Peak Demand"]
    acts = ["Generation", "Transmission", "Distribution", "Retail Marketing", "Wholesale Marketing"]
    activity = [*WHO, "State", "Ownership Type", *acts]
    files = {
        "Sales_Ult_Cust": {
            "States": [
                *SALES,
                sale(1, "Acme Power Co", "A", "OH", "Investor Owned", 1000.5, 900, 40),
                sale(1, "Acme Power Co", "C", "OH", "Investor Owned", 200, 5000, 60),
                sale(1, "Acme Power Co", "A", "KY", "Investor Owned", 50, 40, 10),
                sale(2, "Elm Energy LLC", "B", "OH", "Retail Power Marketer", 700, 4000, 55),
                sale(99999, "Adjustment 2025", "A", "OH", "", 9, 9, 9999),
                ["To calculate a state total, add the parts."],
            ],
            "Territories": [
                *SALES,
                sale(3, "Island Power", "A", "GU", "State", 5, 4, 3),
            ],
        },
        "Short_Form": {
            "861S": [
                [
                    *WHO,
                    "Ownership",
                    "State",
                    "Total Revenue (Thousand Dollars)",
                    "Total Sales (MWh)",
                    "Total Customers",
                ],
                [2025, 4, "City of Sampleton - (OH)", "Municipal", "OH", 8.5, 70, 6],
                [2025, 5, "Village of Example", "Municipal", "OH", ".", ".", "."],
            ]
        },
        "Operational_Data": {
            "States": [
                [*peaks, "Net Generation"],
                [2025, 1, "Acme Power Co", "OH", "Investor Owned", 12.5, 14, 0],
            ],
            "Territories": [
                [*peaks, "Net Generation"],
                [2025, 3, "Island Power", "GU", "State", 1, 2, 3],
            ],
        },
        "Utility_Data": {
            "States": [
                activity,
                [2025, 1, "Acme Power Co", "OH", "Investor Owned", "Y", "N", "Y", "", ""],
            ],
            "Territories": [
                activity,
                [2025, 3, "Island Power", "GU", "State", "Y", "", "", "", ""],
            ],
        },
        "Service_Territory": {
            "Counties": [
                [*WHO, "Short Form", "State", "County"],
                [2025, 1, "Acme Power Co", "", "OH", "St. Example"],
                [2025, 1, "Acme Power Co", "", "KY", "Oak"],
                [2025, 4, "City of Sampleton - (OH)", "Y", "OH", "St. Example"],
            ]
        },
    }
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as made:
        for name, sheets in files.items():
            made.writestr(f"{name}_{year}.xlsx", book(sheets))
    return packed.getvalue()


RECORD = {
    "id": 7,
    "conceptrecid": "4127028",
    "files": [
        {"key": f"eia861-{year}.zip", "links": {"self": f"https://zenodo.org/files/{year}"}}
        for year in (2024, 2025, 2001)
    ],
}


async def ask(
    settings: Settings, record: Any = RECORD, content: bytes | None = None, **options: Any
) -> dict[str, Any]:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/records":
            return httpx.Response(200, json={"hits": {"hits": [record]}})
        assert request.url.path == "/files/2025"
        return httpx.Response(200, content=archive() if content is None else content)

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    try:
        adapter = ElectricUtilitiesAdapter(settings, http)
        data: dict[str, Any] = (await call_adapter(adapter, "utilities.search", options)).data
        return data
    finally:
        await http.close()


@pytest.fixture(autouse=True)
def few(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(electric_utilities, "_LEAST_UTILITIES", 3)


async def test_wires_and_power_are_counted_apart(settings: Settings) -> None:
    first, second, *rest = (await ask(settings))["utilities"]
    assert (first["utility"], first["states"]) == ("Acme Power Co", ["KY", "OH"])
    assert (first["customers_connected"], first["customers_supplied"]) == (110, 50)
    assert (first["revenue_usd"], first["sales_megawatthours"]) == (1_250_500, 940)
    assert (first["summer_peak_megawatts"], first["winter_peak_megawatts"]) == (12.5, 14)
    assert first["activities"] == ["generates power", "runs local lines"]
    assert first["counties"] == ["Oak, KY", "St. Example, OH"]
    assert second["customers_supplied"] == 55
    assert "customers_connected" not in second
    # The estimate for a whole state is no company.
    assert [row["utility"] for row in rest] == [
        "City of Sampleton",
        "Island Power",
        "Village of Example",
    ]


@pytest.mark.parametrize(
    ("options", "names"),
    [
        ({"state": "KY"}, ["Acme Power Co"]),
        ({"state": "OH", "county": "St Example County"}, ["Acme Power Co", "City of Sampleton"]),
        ({"ownership": "Municipal", "min_customers": 1}, ["City of Sampleton"]),
        ({"min_revenue_usd": 8_000, "max_revenue_usd": 9_000}, ["City of Sampleton"]),
        ({"min_peak_megawatts": 10}, ["Acme Power Co"]),
        ({"name": "elm energy"}, ["Elm Energy LLC"]),
        ({"name": "Acme Power Company"}, ["Acme Power Co"]),
        ({"limit": 1, "offset": 1}, ["Elm Energy LLC"]),
    ],
)
async def test_filters(settings: Settings, options: dict[str, Any], names: list[str]) -> None:
    data = await ask(settings, **options)
    assert [row["utility"] for row in data["utilities"]] == names


async def test_a_state_limits_the_figures(settings: Settings) -> None:
    row = (await ask(settings, state="KY"))["utilities"][0]
    assert (row["customers_connected"], row["figures_cover"]) == (10, "KY")


@pytest.mark.parametrize(
    ("record", "content"),
    [
        (RECORD | {"conceptrecid": "1"}, None),
        (RECORD | {"files": []}, None),
        (RECORD, b"<html>Sorry</html>"),
        (RECORD, archive(2024)),
    ],
)
async def test_another_reply_is_an_error(settings: Settings, record: Any, content: Any) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, record, content)


@pytest.mark.parametrize(
    "options",
    [{"county": "Oak"}, {"state": "ZZ"}, {"min_customers": 5, "max_customers": 1}],
)
async def test_unclear_questions_are_refused(settings: Settings, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, **options)
