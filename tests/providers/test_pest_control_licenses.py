"""Licensed pest control and termite companies from the lists of four states. Made-up names."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import pest_control_licenses as module
from pergamon.providers import state_license_lists
from pergamon.providers.licenses_sources import BusinessLicensesAdapter

TX_PEST = """TPCL, ACCOUNT_TYPE, CATEGORIES, LEGAL_BUSINESS_NAME, DBA, COUNTY, OPERATOR, \
INSURANCE_EXPIRED, LICENSE_EXPIRED, LICENSE_ISSUED, LICENSE_RENEWED
"0570001","COMMERCIAL BUSINESS","PTX","BIRCH PEST INC","BIRCH BUGS","HARRIS","JO DOE",\
"03/30/2027","08/31/2027","10/18/2004","08/31/2026"
"0570002","COMMERCIAL BUSINESS","L","ELM LAWNS","ELM LAWNS","TRAVIS","JO DOE",\
"03/30/2026","08/31/2026","10/18/2024","08/31/2025"
"""

CA_PEST = """Agency Name\tLicense Type\tSpeciality Code\tLicense Number\tIndiv/Org\tOrg/Last Name\t\
First Name\tAddress Line 1\tAddress Line 2\tCity\tCounty\tState\tZip\tOriginal Issue Date\t\
Expiration Date\tLicense Status
Board\tBranch Office\tPest & Termite Control\t731\tO\tOak Pest Inc Dba Elm Pest\t\t2 Bent Ave\t\t\
San Marcos\tSan Diego\tCA\t92069\t12-15-1953\t12-31-2035\tActive
Board\tOperator\tTermite Control\t99\tI\tDoe\tJo\t1 Home St\t\tSan Marcos\tSan Diego\tCA\t92069\t\
01-01-2001\t06-30-2027\tActive
"""


def florida(rows: list[dict[str, Any]], whole: bool = True) -> dict[str, Any]:
    names = ["Oak Pest LLC", "Birch Termite Inc"]
    values = {
        "D0": ["JB1", "JB2"],
        "D1": names,
        "D2": ["Active", "Expired"],
        "D3": ["Dade", "Pasco"],
        "D4": ["7 Palm Way\r\nMiami 33101"],
        "D5": ["Miami", "Hudson"],
        "D6": ["FL"],
        "D7": ["(305) 555-0103"],
        "D8": ["", "Fumigation, Termite and Other WDO Control"],
    }
    lists = iter(values)
    schema = [
        {"N": f"G{at}", "T": 7} if at in (3, 4) else {"N": f"G{at}", "T": 1, "DN": next(lists)}
        for at in range(11)
    ]
    rows = [{"S": schema, **rows[0]}, *rows[1:]]
    found = {"PH": [{"DM0": rows}], "IC": whole, "ValueDicts": values}
    return {"results": [{"result": {"data": {"dsr": {"DS": [found]}}}}]}


def stamp(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=UTC).timestamp() * 1000)


FL_PEST = florida(
    [
        # An older term, then the one that counts, which repeats all but three columns.
        {"C": [0, 0, 1, stamp(2026, 3, 31), "1900-01-01T00:00:00", 0, 0, 0, 0, 0, 0]},
        {"C": [0, stamp(2027, 3, 31), 1], "R": 0b01111110011},
        # The state comes from the row above. There is no street, phone or kind of work.
        {
            "C": [1, 1, 1, stamp(2026, 1, 31), stamp(2020, 5, 1), 1, 1],
            "R": 1 << 8,
            "Ø": 1 << 6 | 1 << 9 | 1 << 10,
        },
    ]
)


NEW_YORK: list[dict[str, Any]] = [
    {
        "business_agency_name": "OAK EXTERMINATING",
        "registration_number": "127",
        "city": "BRONX",
        "state": "NY",
        "registration_effective_date": "2025-03-01T00:00:00.000",
        "registration_expiration_date": "2028-02-29T00:00:00.000",
        "pesticide_category_desc": work,
    }
    for work in ("Public Health", "Structural & Rodent Control")
]


def box_page(*files: tuple[str, str, int]) -> str:
    items = [{"name": name, "typedID": number, "contentUpdated": at} for name, number, at in files]
    data = json.dumps({"/app-api/enduserapp/shared-folder": {"items": items}})
    return f"<script>Box.postStreamData = {data};</script>"


class States:
    def __init__(self) -> None:
        self.asked: list[httpx.Request] = []
        self.instead: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        url = request.url
        if url.host in self.instead:
            return self.instead[url.host]
        if url.host == "data.ny.gov":
            return httpx.Response(200, json=NEW_YORK)
        if url.host == module._FL_HOST:
            if request.method == "POST":
                return httpx.Response(200, json=FL_PEST)
            about = {"id": 77, "LastRefreshTime": "2026-12-26T09:05:17.16"}
            return httpx.Response(200, json={"models": [about]})
        if url.host == "dca.app.box.com":
            if url.path == "/index.php":
                return httpx.Response(200, text=CA_PEST)
            page = box_page(
                ("StructuralPest_Data00.xls", "f_1", 1_700_000_000),
                ("StructuralPest_Data00.xls", "f_2", 1_796_000_000),
                ("Readme.txt", "f_3", 1_797_000_000),
            )
            return httpx.Response(200, html=page)
        assert url.host == "texasagriculture.gov"
        headers = {"last-modified": "Mon, 21 Dec 2026 07:00:00 GMT"}
        return httpx.Response(200, text=TX_PEST, headers=headers)


class Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return datetime(2026, 12, 26, tzinfo=tz)


@pytest.fixture
def states(monkeypatch):
    monkeypatch.setattr(state_license_lists, "datetime", Clock)
    return States()


async def ask(states: States, settings: Any, **options: Any) -> dict[str, Any]:
    transport = httpx.MockTransport(states)
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        result = await call_adapter(BusinessLicensesAdapter(http), module.CAPABILITY, options)
    finally:
        await http.close()
    assert len(result.primitives) == result.data["count"]
    return result.data


async def test_pest_control_companies_of_every_state(states, settings):
    data = await ask(states, settings, active_only=False)
    rows = {row["company_name"]: row for row in data["licenses"]}
    assert sorted(rows) == [
        "BIRCH PEST INC",
        "Birch Termite Inc",
        "ELM LAWNS",
        "OAK EXTERMINATING",
        "Oak Pest Inc",
        "Oak Pest LLC",
    ]
    assert rows["Oak Pest Inc"]["doing_business_as"] == "Elm Pest"
    assert (
        "expiration_date" not in rows["Oak Pest Inc"] and rows["Oak Pest Inc"]["status"] == "Active"
    )
    assert rows["BIRCH PEST INC"]["work"] == ["Pest", "Termite", "Category X"]
    assert rows["ELM LAWNS"]["status"] == "Expired"
    assert rows["OAK EXTERMINATING"]["work"] == ["Public Health", "Structural & Rodent Control"]
    oak, birch = rows["Oak Pest LLC"], rows["Birch Termite Inc"]
    assert (oak["expiration_date"], oak["status"], oak["county"]) == (
        "2027-03-31",
        "Active",
        "Miami-Dade",
    )
    assert (oak["address"], oak["zip_code"], oak["phone"]) == (
        "7 Palm Way",
        "33101",
        "305-555-0103",
    )
    assert oak["work"] == ["Fumigation", "Termite and Other WDO Control"] and "issued_on" not in oak
    assert (birch["status"], birch["issued_on"], birch["city"]) == (
        "Expired",
        "2020-05-01",
        "Hudson",
    )
    newest = [r for r in states.asked if r.url.path == "/index.php"]
    assert newest[0].url.params["file_id"] == "f_2"
    query = next(r for r in states.asked if r.method == "POST")
    assert "'Pest Control Business'" in query.content.decode()


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"work": "termite"}, ["BIRCH PEST INC", "Oak Pest Inc", "Oak Pest LLC"]),
        ({"city": "bronx"}, ["OAK EXTERMINATING"]),
        ({"county": "Harris County"}, ["BIRCH PEST INC"]),
        ({"company_name": "Oak Pest"}, ["Oak Pest Inc", "Oak Pest LLC"]),
        ({"company_name": "elm pest"}, ["Oak Pest Inc"]),
        ({"license_number": "570001"}, ["BIRCH PEST INC"]),
        ({"expires_to": date(2027, 6, 30)}, ["Oak Pest LLC"]),
        ({"issued_from": date(2000, 1, 1)}, ["BIRCH PEST INC"]),
        ({"limit": 1, "offset": 1}, ["OAK EXTERMINATING"]),
    ],
)
async def test_filters(states, settings, options, expected):
    data = await ask(states, settings, **options)
    assert [row["company_name"] for row in data["licenses"]] == expected


async def test_a_list_without_a_column_says_so(states, settings):
    data = await ask(states, settings, city="Bronx")
    assert "Texas gives no city, so none of its rows can fit." in data["note"]


async def test_a_state_that_is_not_read_or_does_not_answer(states, settings):
    data = await ask(states, settings, state=["Ohio", "TX"])
    assert list(data["not_searched"]) == ["OH"] and data["total"] == 1
    none = await ask(states, settings, state="OH")
    assert none["total"] is None and "do not read this as a no" in none["note"]
    states.instead["data.ny.gov"] = httpx.Response(503)
    data = await ask(states, settings, state=["NY", "TX"])
    assert "New York did not answer" in data["not_searched"]["NY"]


@pytest.mark.parametrize(
    ("state", "host", "reply"),
    [
        ("CA", "dca.app.box.com", "<html>Sign in</html>"),
        ("TX", "texasagriculture.gov", TX_PEST.replace("TPCL,", "NUMBER,")),
        ("NY", "data.ny.gov", "[]"),
        ("FL", module._FL_HOST, "{}"),
        ("FL", module._FL_HOST, json.dumps({"models": [{"id": 1}]})),
    ],
)
async def test_a_foreign_reply_is_an_error(states, settings, state, host, reply):
    states.instead[host] = httpx.Response(200, text=reply)
    with pytest.raises(UpstreamError):
        await ask(states, settings, state=state)


def test_a_cut_report_is_an_error():
    with pytest.raises(UpstreamError, match="more rows than one reply"):
        module.power_bi_rows(florida([{"C": [0] * 11}], whole=False))
    with pytest.raises(UpstreamError, match="did not send its table"):
        module.power_bi_rows(florida([{"C": [0]}]))


@pytest.mark.parametrize("wrong", [{"state": "Atlantis"}, {"company_name": "&&"}, {"work": "x"}])
def test_wrong_options_are_refused(wrong):
    with pytest.raises(ValidationError):
        module.PestControlLicenses(**wrong)
