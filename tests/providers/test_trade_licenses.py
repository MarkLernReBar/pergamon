"""Licensed asbestos and pest control companies from the lists of the states. Made-up names."""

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
from pergamon.providers import trade_licenses as module
from pergamon.providers.licenses_sources import BusinessLicensesAdapter
from pergamon.providers.trade_licenses import TradeLicenses

SEARCH = "trade_licenses.search"

CA_ASBESTOS = """<p>This list was last updated on 12/23/2026</p><table>
<tr><th>Reg #</th><th>CSLB #</th><th>Employer/DBA</th></tr>
<tr><td><a href="acruDetails.asp?regno=11">11</a></td><td>900001</td>
<td>Oak &amp; Elm Abatement, Inc.<br /> DBA: Bramblewick Environmental</td><td>&nbsp;</td>
<td>Rancho Cordova&nbsp; CA</td><td>6/18/2027</td><td>916-555-0101</td></tr>
<tr><td><a href="acruDetails.asp?regno=12">12</a></td><td>900002</td><td>Birch Removal<br /></td>
<td>&nbsp;</td><td>Reno&nbsp; NV</td><td>8/4/2026</td><td></td></tr></table>"""

WA_ASBESTOS = """<table>
<tr><th>Name and Location</th><th>Revocation Date</th></tr>
<tr><td><strong>FIR DEMOLITION LLC<br /></strong>UBI: <a>600000001</a><br />AUBURN, WA 98001</td>
<td>05/01/2026</td></tr></table>
<p>This list was last updated December 24, 2026.</p><table>
<tr><th>Contractor</th><th>Contact</th><th>Certification</th></tr>
<tr><td><strong>OAK ABATEMENT LLC<br />UBI: <a>600000002</a></strong><br />1 Lake St<br />
SEATTLE, WA &nbsp;98104</td><td>Jo Doe<br />206-555-0102<br /><a>jo@example.com</a></td>
<td>ABCN00000001<br />12/31/2027</td></tr></table>"""

FL_ASBESTOS = "\n".join(
    '"59","' + '","'.join(line) + '"'
    for line in (
        "ZA|OAK INDUSTRIAL, INC.|JO DOE||5 BAY ST|STE 2||TAMPA|FL|33602|39|0000120|C|A|05/22/1996|"
        "12/10/2025|11/30/2027|||ZA0000120|".split("|"),
        "AX|DOE, JO|OAK INDUSTRIAL, INC.||5 BAY ST|||TAMPA|FL|33602|39|0000021|C|A|04/09/1996|"
        "12/03/2008|11/30/2028|||AX0000021|".split("|"),
    )
)

VA_ASBESTOS = (
    "BOARD\tOCCUPATION\tCERTIFICATE #\tINDIVIDUAL NAME\tBUSINESS NAME\tFIRST LINE ADDRESS\t"
    "SECOND LINE ADDRESS\tCITY\tSTATE\tFIVE DIGIT ZIP CODE\tEXPIRATION DATE\tCERTIFICATION DATE\t"
    "EMAILADDRESS\n"
    "33\t06\t000459\t\tELM INC\t4 VIEW RD\t\tROANOKE\tVA\t24017\t04/30/2027\t04/02/1993\t"
    "jo@example.com\n"
)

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


def socrata(url: httpx.URL) -> list[dict[str, Any]] | None:
    tables = {
        "f677-ahd9": [
            {
                "name": "Oak Labs, LLC",
                "certno": "C-9",
                "expdate": "2027-12-14T00:00:00.000",
                "city": "Dover",
                "state": "DE",
                "zipcode": "8052",
                "phone1": "(302) 555-0104",
                "certtype": "Professional Service Firms",
            }
        ],
        "kt5u-9dcu": [
            {
                "contractor_id_numb": "18",
                "contractor_name": "ELM, LLC DBA BIRCH",
                "address": "NA",
                "city": "CICERO",
                "state": "IL",
                "county": "COOK",
                "cert_expiration_date": "2017-09-03T00:00:00.000",
                "phone": "NA",
            }
        ],
        "h8u2-6ejg": [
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
        ],
    }
    return tables.get(url.path.rsplit("/", 1)[-1].removesuffix(".json"))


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
        if (rows := socrata(url)) is not None:
            return httpx.Response(200, json=rows)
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
        texts = {
            "www.dir.ca.gov": CA_ASBESTOS,
            "www.lni.wa.gov": WA_ASBESTOS,
            "www2.myfloridalicense.com": FL_ASBESTOS,
            "www.dpor.virginia.gov": VA_ASBESTOS,
            "texasagriculture.gov": TX_PEST,
        }
        headers = {"last-modified": "Mon, 21 Dec 2026 07:00:00 GMT"}
        return httpx.Response(200, text=texts[url.host], headers=headers)


class Clock(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:
        return datetime(2026, 12, 26, tzinfo=tz)


@pytest.fixture
def states(monkeypatch):
    monkeypatch.setattr(module, "datetime", Clock)
    return States()


async def ask(states: States, settings: Any, **options: Any) -> dict[str, Any]:
    transport = httpx.MockTransport(states)
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        result = await call_adapter(BusinessLicensesAdapter(http), SEARCH, options)
    finally:
        await http.close()
    assert len(result.primitives) == result.data["count"]
    return result.data


async def test_asbestos_companies_of_every_state(states, settings):
    data = await ask(states, settings, trade="asbestos")
    rows = {row["license_state"]: row for row in data["licenses"]}
    assert sorted(rows) == ["CA", "DE", "FL", "VA", "WA"]
    assert data["not_active_left_out"] == 3  # One ran out in California and Illinois, one revoked.
    assert "asks for a sign-in" in data["not_searched"]["NY"]
    assert rows["CA"] == {
        "license_state": "CA",
        "company": "Oak & Elm Abatement, Inc.",
        "doing_business_as": "Bramblewick Environmental",
        "license_number": "11",
        "contractor_license_number": "900001",
        "license_type": "Asbestos contractor registration",
        "expires": "2027-06-18",
        "city": "Rancho Cordova",
        "address_state": "CA",
        "phone": "916-555-0101",
        "status": "Active",
        "source_url": "https://www.dir.ca.gov/databases/doshacru/acruList.asp",
    }
    assert (rows["FL"]["license_number"], rows["FL"]["county"]) == ("ZA0000120", "Hillsborough")
    assert rows["DE"]["zip_code"] == "08052"
    assert (rows["WA"]["phone"], rows["WA"]["city"]) == ("206-555-0102", "SEATTLE")
    assert rows["VA"]["issued"] == "1993-04-02"
    assert data["lists_read"]["WA"]["updated"] == "2026-12-24"
    # Persons and their addresses stay out.
    sent = json.dumps(data).lower()
    assert not any(one in sent for one in ("jo doe", "doe, jo", "example.com"))


async def test_an_ended_license_says_so(states, settings):
    data = await ask(states, settings, trade="asbestos", company="Fir Demolition", state="WA")
    assert data["licenses"] == [] and data["not_active_left_out"] == 1
    assert "Set status to any" in data["note"]
    every = await ask(states, settings, trade="asbestos", state=["wa", "Illinois"], status="any")
    assert {row["company"]: row["status"] for row in every["licenses"]} == {
        "ELM, LLC": "Expired",
        "FIR DEMOLITION LLC": "Revoked",
        "OAK ABATEMENT LLC": "Active",
    }


async def test_pest_control_companies_of_every_state(states, settings):
    data = await ask(states, settings, trade="pest_control", status="any")
    rows = {row["company"]: row for row in data["licenses"]}
    assert sorted(rows) == [
        "BIRCH PEST INC",
        "Birch Termite Inc",
        "ELM LAWNS",
        "OAK EXTERMINATING",
        "Oak Pest Inc",
        "Oak Pest LLC",
    ]
    assert rows["Oak Pest Inc"]["doing_business_as"] == "Elm Pest"
    assert "expires" not in rows["Oak Pest Inc"] and rows["Oak Pest Inc"]["status"] == "Active"
    assert rows["BIRCH PEST INC"]["work"] == ["Pest", "Termite", "Category X"]
    assert rows["ELM LAWNS"]["status"] == "Expired"
    assert rows["OAK EXTERMINATING"]["work"] == ["Public Health", "Structural & Rodent Control"]
    oak, birch = rows["Oak Pest LLC"], rows["Birch Termite Inc"]
    assert (oak["expires"], oak["status"], oak["county"]) == ("2027-03-31", "Active", "Miami-Dade")
    assert (oak["address"], oak["zip_code"], oak["phone"]) == (
        "7 Palm Way",
        "33101",
        "305-555-0103",
    )
    assert oak["work"] == ["Fumigation", "Termite and Other WDO Control"] and "issued" not in oak
    assert (birch["status"], birch["issued"], birch["city"]) == ("Expired", "2020-05-01", "Hudson")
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
        ({"company": "Oak Pest"}, ["Oak Pest Inc", "Oak Pest LLC"]),
        ({"company": "elm pest"}, ["Oak Pest Inc"]),
        ({"license_number": "570001"}, ["BIRCH PEST INC"]),
        ({"expires_to": date(2027, 6, 30)}, ["Oak Pest LLC"]),
        ({"issued_from": date(2000, 1, 1)}, ["BIRCH PEST INC"]),
        ({"limit": 1, "offset": 1}, ["OAK EXTERMINATING"]),
    ],
)
async def test_filters(states, settings, options, expected):
    data = await ask(states, settings, trade="pest_control", **options)
    assert [row["company"] for row in data["licenses"]] == expected


async def test_a_list_without_a_column_says_so(states, settings):
    data = await ask(states, settings, trade="pest_control", city="Bronx")
    assert "Texas gives no city, so none of its rows can fit." in data["note"]


async def test_a_state_that_is_not_read_or_does_not_answer(states, settings):
    data = await ask(states, settings, trade="pest_control", state=["Ohio", "TX"])
    assert list(data["not_searched"]) == ["OH"] and data["total"] == 1
    none = await ask(states, settings, trade="pest_control", state="OH")
    assert none["total"] is None and "do not read this as a no" in none["note"]
    states.instead["data.ny.gov"] = httpx.Response(503)
    data = await ask(states, settings, trade="pest_control", state=["NY", "TX"])
    assert "New York did not answer" in data["not_searched"]["NY"]


@pytest.mark.parametrize(
    ("trade", "state", "host", "reply"),
    [
        ("asbestos", "CA", "www.dir.ca.gov", "<html>Sign in</html>"),
        ("asbestos", "WA", "www.lni.wa.gov", "<html>Sign in</html>"),
        ("asbestos", "WA", "www.lni.wa.gov", WA_ASBESTOS.replace("ABCN00000001", "soon")),
        ("asbestos", "FL", "www2.myfloridalicense.com", "<html>Sign in</html>"),
        ("asbestos", "VA", "www.dpor.virginia.gov", "<html>Sign in</html>"),
        ("asbestos", "VA", "www.dpor.virginia.gov", VA_ASBESTOS.replace("04/30/2027", "April")),
        ("asbestos", "DE", "data.delaware.gov", "{}"),
        ("asbestos", "DE", "data.delaware.gov", "[]"),
        ("pest_control", "CA", "dca.app.box.com", "<html>Sign in</html>"),
        ("pest_control", "TX", "texasagriculture.gov", TX_PEST.replace("TPCL,", "NUMBER,")),
        ("pest_control", "FL", module._FL_HOST, "{}"),
        ("pest_control", "FL", module._FL_HOST, json.dumps({"models": [{"id": 1}]})),
    ],
)
async def test_a_foreign_reply_is_an_error(states, settings, trade, state, host, reply):
    states.instead[host] = httpx.Response(200, text=reply)
    with pytest.raises(UpstreamError):
        await ask(states, settings, trade=trade, state=state)


def test_a_cut_report_is_an_error():
    with pytest.raises(UpstreamError, match="more rows than one reply"):
        module.power_bi_rows(florida([{"C": [0] * 11}], whole=False))
    with pytest.raises(UpstreamError, match="did not send its table"):
        module.power_bi_rows(florida([{"C": [0]}]))


@pytest.mark.parametrize("wrong", [{"state": "Atlantis"}, {"state": []}, {"company": "&&"}])
def test_wrong_options_are_refused(wrong):
    with pytest.raises(ValidationError):
        TradeLicenses(trade="asbestos", **wrong)


async def test_a_company_that_put_its_license_to_rest_is_not_active(states, settings):
    states.instead["www2.myfloridalicense.com"] = httpx.Response(
        200, text=FL_ASBESTOS.replace('"C","A"', '"C","I"')
    )
    data = await ask(states, settings, trade="asbestos", state="FL", status="any")
    assert [row["status"] for row in data["licenses"]] == ["Inactive"]


async def test_a_stray_quote_does_not_swallow_the_next_company(states, settings):
    row = VA_ASBESTOS.splitlines()[1]
    states.instead["www.dpor.virginia.gov"] = httpx.Response(
        200,
        text=VA_ASBESTOS
        + row.replace("ELM INC", '"THE" OAK INC')
        + "\n"
        + row.replace("ELM INC", '"FIR INC')
        + "\n"
        + row.replace("ELM INC", "ASH INC")
        + "\n",
    )
    data = await ask(states, settings, trade="asbestos", state="VA")
    assert data["total"] == 4 and data["licenses"][-1]["company"] == "ELM INC"
