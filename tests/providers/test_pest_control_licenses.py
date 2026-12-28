"""Licensed pest control and termite companies from the lists of four states. Made-up names."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from old_calls import call
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.local import AsyncLocal
from pergamon.providers import pest_control_licenses as module
from pergamon.providers import state_license_lists
from pergamon.providers.licenses_sources import BusinessLicensesAdapter
from pergamon.research import RecordCall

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


OLD = "business-licenses:trade_licenses.search"
NEW = "business-licenses:pest_control_licenses.search"
LATER, EARLIER = stamp(2099, 6, 30), stamp(2025, 6, 30)


def report(*rows: tuple[str, str, str | None, int | None, str]) -> dict[str, Any]:
    """A Florida report with a number, name, status, last day and mailing state in each row."""
    packed = []
    for number, name, status, last, state in rows:
        cells = [number, name, status, last, None, "Polk", None, "Elmtown", state, None, None]
        packed.append(
            {
                "C": [cell for cell in cells if cell is not None],
                "Ø": sum(1 << at for at, cell in enumerate(cells) if cell is None),
            }
        )
    return florida(packed)


STATUSES = report(
    ("JB11", "Ash Pest LLC", "Active", LATER, "FL"),
    ("JB12", "Beech Pest LLC", "Active", LATER, "GA"),
    ("JB13", "Cedar Pest LLC", "Active", EARLIER, "FL"),
    ("JB14", "Dogwood Pest LLC", "Expired", EARLIER, "FL"),
    ("JB15", "Fir Pest LLC", "Revoked", LATER, "FL"),
    ("JB16", "Gum Pest LLC", "Unknown", LATER, "FL"),
    ("JB17", "Hazel Pest LLC", "", LATER, "FL"),
    ("JB18", "Ivy Pest LLC", None, None, "FL"),
)


class FloridaStatuses(States):
    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == module._FL_HOST, "Only the state asked for is read"
        about = {"models": [{"id": 77, "LastRefreshTime": "2026-12-26T09:05:17.16"}]}
        return httpx.Response(200, json=STATUSES if request.method == "POST" else about)


@pytest.mark.parametrize(
    ("operation", "only_active", "every", "name", "state", "home"),
    [
        (
            OLD,
            {"trade": "pest_control", "status": "active"},
            {"trade": "pest_control", "status": "any"},
            "company",
            "license_state",
            "address_state",
        ),
        (NEW, {"active_only": True}, {"active_only": False}, "company_name", "licensing_state",
         "state"),
    ],
)  # fmt: skip
async def test_pin_only_a_stated_and_running_license_is_active(
    states, settings, operation, only_active, every, name, state, home
):
    """The old and the new operation tell the same, and a mailing address is not the license."""
    florida_only = FloridaStatuses()
    active = await call(settings, florida_only, operation, state="FL", limit=10, **only_active)
    rows = active.data["licenses"]
    assert [(r[name], r["status"], r[state], r[home]) for r in rows] == [
        ("Ash Pest LLC", "Active", "FL", "FL"),
        ("Beech Pest LLC", "Active", "FL", "GA"),
    ]
    assert active.data["not_active_left_out"] == 6
    assert "status is Unknown for 3 of them" in active.data["note"]
    assert active.primitives[1].location == "Elmtown, GA"
    assert active.primitives[1].summary.endswith("JB12, Active, Florida.")
    assert active.primitives[1].identifiers == {"pest_control_license": "FL:JB12"}
    # The options that leave ended licenses out are the default.
    plain = {key: value for key, value in only_active.items() if key == "trade"}
    default = await call(settings, florida_only, operation, state="FL", **plain)
    assert [row[name] for row in default.data["licenses"]] == [row[name] for row in rows]

    whole = await call(settings, florida_only, operation, state="FL", limit=10, **every)
    told = {r["license_number"]: (r["status"], r.get("status_stated")) for r in
            whole.data["licenses"]}  # fmt: skip
    assert told == {
        "JB11": ("Active", "Active"),
        "JB12": ("Active", "Active"),
        "JB13": ("Expired", "Active"),
        "JB14": ("Expired", "Expired"),
        "JB15": ("Revoked", "Revoked"),
        "JB16": ("Unknown", "Unknown"),
        "JB17": ("Unknown", None),
        "JB18": ("Unknown", None),
    }
    # The old operation sorts by name, so it does not say that the ended ones stand last.
    assert ("stand last" in whole.data["note"]) == (operation == NEW)
    ended = [r["status"] != "Active" for r in whole.data["licenses"]]
    assert ended == sorted(ended) or operation == OLD


async def test_a_short_license_record_names_what_it_leaves_out(states, settings):
    provider, _, capability = NEW.partition(":")
    asked = RecordCall(provider=provider, capability=capability, options={"state": "FL"})
    transport = httpx.MockTransport(FloridaStatuses())
    async with AsyncLocal(settings=settings, transport=transport, resolve_dns=False) as local:
        source = (await local.read_records(asked)).sources[0]
    assert source.records[1].facts == {
        "summary": "Pest control business JB12, Active, Florida.",
        "industry": "Pest control",
        "location": "Elmtown, GA",
        "status": "Active",
        "license_type": "Pest control business",
        "expiration_date": "2099-06-30",
        "license_number": "JB12",
    }
    assert {"licensing_state", "state", "status_stated", "agency"} <= {*source.not_shown.names}
    assert "status is Unknown for 3 of them" in source.limitations


def test_a_stated_end_stands_before_a_blank_of_the_same_term():
    rows = [
        {"license_number": "1", "expiration_date": "2099-01-01", **status}
        for status in ({}, {"status_stated": "Revoked"})
    ]
    for order in (rows, rows[::-1]):
        (kept,) = module._join_work([dict(row) for row in order])
        assert kept["status_stated"] == "Revoked"


async def test_pin_the_old_operation_takes_only_the_whole_number_or_city(states, settings):
    """A number that is nowhere gave no row. A longer one belongs to another company."""
    old = {"trade": "pest_control", "status": "any"}
    none = await call(settings, states, OLD, license_number="57000", **old)
    assert none.data["licenses"] == [] and none.data["total"] == 0
    assert "2 longer numbers hold 57000 and are left out." in none.data["note"]
    assert (await call(settings, states, OLD, city="San", **old)).data["total"] == 0
    one = await call(settings, states, OLD, license_number="570001", **old)
    assert [row["license_number"] for row in one.data["licenses"]] == ["0570001"]


async def test_a_number_that_is_only_near_is_named_as_such(states, settings):
    data = await ask(states, settings, license_number="57000", active_only=False)
    assert [row["license_number"] for row in data["licenses"]] == ["0570001", "0570002"]
    assert "No number is exactly 57000. These only hold it." in data["note"]
