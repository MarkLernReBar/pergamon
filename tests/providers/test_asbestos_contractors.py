"""Companies licensed to remove asbestos, from the lists of six states. Made-up names."""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from old_calls import call
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import asbestos_contractors as module
from pergamon.providers import state_license_lists

CA = """<p>This list was last updated on 12/23/2026</p><table>
<tr><th>Reg #</th><th>CSLB #</th><th>Employer/DBA</th></tr>
<tr><td><a href="acruDetails.asp?regno=11">11</a></td><td>900001</td>
<td>Oak &amp; Elm Abatement, Inc.<br /> DBA: Bramblewick Environmental</td><td>Roofing only</td>
<td>Rancho Cordova&nbsp; CA</td><td>6/18/2027</td><td>916-555-0101</td></tr>
<tr><td><a href="acruDetails.asp?regno=12">12</a></td><td>900002</td><td>Birch Removal<br /></td>
<td>&nbsp;</td><td>Reno&nbsp; NV</td><td>8/4/2026</td><td></td></tr></table>"""

WA = """<table>
<tr><th>Name and Location</th><th>Revocation Date</th></tr>
<tr><td><strong>FIR DEMOLITION LLC<br /></strong>UBI: <a>600000001</a><br />AUBURN, WA 98001</td>
<td>05/01/2026</td></tr></table>
<p>This list was last updated December 24, 2026.</p><table>
<tr><th>Contractor</th><th>Contact</th><th>Certification</th></tr>
<tr><td><strong>OAK ABATEMENT LLC<br />UBI: <a>600000002</a></strong><br />1 Lake St<br />
SEATTLE, WA &nbsp;98104</td><td>Jo Doe<br />206-555-0102<br /><a>jo@example.com</a></td>
<td>ABCN00000001<br />12/31/2027</td></tr></table>"""

FL = "\n".join(
    '"59","' + '","'.join(line) + '"'
    for line in (
        "ZA|OAK INDUSTRIAL, INC.|JO DOE||5 BAY ST|STE 2||TAMPA|FL|33602|39|0000120|C|A|05/22/1996|"
        "12/10/2025|11/30/2027|||ZA0000120|".split("|"),
        "AX|DOE, JO|OAK INDUSTRIAL, INC.||5 BAY ST|||TAMPA|FL|33602|39|0000021|C|A|04/09/1996|"
        "12/03/2008|11/30/2028|||AX0000021|".split("|"),
    )
)

VA = (
    "BOARD\tOCCUPATION\tCERTIFICATE #\tINDIVIDUAL NAME\tBUSINESS NAME\tFIRST LINE ADDRESS\t"
    "SECOND LINE ADDRESS\tCITY\tSTATE\tFIVE DIGIT ZIP CODE\tEXPIRATION DATE\tCERTIFICATION DATE\t"
    "EMAILADDRESS\n"
    "33\t06\t000459\t\tELM INC\t4 VIEW RD\t\tROANOKE\tVA\t24017\t04/30/2027\t04/02/1993\t"
    "jo@example.com\n"
)

TABLES: dict[str, list[dict[str, Any]]] = {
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
}


class States:
    def __init__(self) -> None:
        self.asked: list[str] = []
        self.instead: dict[str, httpx.Response] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, name = request.url.host, request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
        self.asked.append(host)
        if host in self.instead:
            return self.instead[host]
        if name in TABLES:
            return httpx.Response(200, json=TABLES[name])
        texts = {
            "www.dir.ca.gov": CA,
            "www.lni.wa.gov": WA,
            "www2.myfloridalicense.com": FL,
            "www.dpor.virginia.gov": VA,
        }
        headers = {"last-modified": "Mon, 21 Dec 2026 07:00:00 GMT"}
        return httpx.Response(200, text=texts[host], headers=headers)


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
        adapter = module.AsbestosContractorsAdapter(http)
        result = await call_adapter(adapter, "contractors.search", options)
    finally:
        await http.close()
    assert len(result.primitives) == result.data["count"]
    return result.data


async def test_every_state(states, settings):
    data = await ask(states, settings, active_only=True)
    rows = {row["licensing_state"]: row for row in data["contractors"]}
    assert sorted(rows) == ["CA", "DE", "FL", "VA", "WA"]
    assert data["not_active_left_out"] == 3  # One ran out in California and Illinois, one revoked.
    assert "asks for a sign-in" in data["not_searched"]["NY"]
    assert "CAPTCHA" in data["not_searched"]["TX"]
    assert rows["CA"] == {
        "licensing_state": "CA",
        "company_name": "Oak & Elm Abatement, Inc.",
        "doing_business_as": "Bramblewick Environmental",
        "license_number": "11",
        "secondary_id": "CSLB 900001",
        "license_type": "Asbestos contractor registration",
        "restrictions": "Roofing only",
        "expiration_date": "2027-06-18",
        "city": "Rancho Cordova",
        "state": "CA",
        "phone": "916-555-0101",
        "status": "Active",
        "agency": "California Department of Industrial Relations (Cal/OSHA)",
        "source_url": "https://www.dir.ca.gov/databases/doshacru/acruList.asp",
    }
    assert (rows["FL"]["license_number"], rows["FL"]["county"]) == ("ZA0000120", "Hillsborough")
    assert rows["DE"]["zip_code"] == "08052"
    assert (rows["WA"]["phone"], rows["WA"]["city"]) == ("206-555-0102", "SEATTLE")
    assert rows["VA"]["issued_on"] == "1993-04-02"
    assert data["lists_read"]["WA"]["updated"] == "2026-12-24"
    # Persons and their addresses stay out.
    sent = json.dumps(data).lower()
    assert not any(one in sent for one in ("jo doe", "doe, jo", "example.com"))


async def test_an_ended_license_says_so(states, settings):
    data = await ask(states, settings, state="WA", company_name="Fir Demolition", active_only=True)
    assert data["contractors"] == [] and data["not_active_left_out"] == 1
    assert "Set active_only to false" in data["note"]
    every = await ask(states, settings, state=["wa", "Illinois"])
    assert [(row["company_name"], row["status"]) for row in every["contractors"]] == [
        ("OAK ABATEMENT LLC", "Active"),
        ("ELM, LLC", "Expired"),
        ("FIR DEMOLITION LLC", "Revoked"),
    ]
    assert every["contractors"][2]["revoked_on"] == "2026-05-01"
    assert every["not_active_in_total"] == 2
    # A place without a value holds no made-up one.
    assert not {"phone", "address"} & set(every["contractors"][1])


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"company_name": "Bramblewick"}, ["Oak & Elm Abatement, Inc."]),
        ({"city": "rancho"}, ["Oak & Elm Abatement, Inc."]),
        ({"city": "Reno"}, ["Birch Removal"]),
        ({"county": "Cook"}, ["ELM, LLC"]),
        ({"license_number": "abcn00000001"}, ["OAK ABATEMENT LLC"]),
        ({"license_number": "CSLB 900001"}, ["Oak & Elm Abatement, Inc."]),
        ({"license_number": "900001"}, ["Oak & Elm Abatement, Inc."]),
        ({"license_number": "600-000-001"}, ["FIR DEMOLITION LLC"]),
        ({"license_number": "9000"}, ["Oak & Elm Abatement, Inc.", "Birch Removal"]),
        ({"issued_from": date(1996, 1, 1)}, ["OAK INDUSTRIAL, INC."]),
        ({"expires_to": date(2027, 4, 30), "active_only": True}, ["ELM INC"]),
        ({"limit": 1, "offset": 1}, ["Oak & Elm Abatement, Inc."]),
    ],
)
async def test_filters(states, settings, options, expected):
    data = await ask(states, settings, **options)
    assert [row["company_name"] for row in data["contractors"]] == expected


async def test_a_state_without_an_open_list_is_not_a_clean_answer(states, settings):
    none = await ask(states, settings, state="Texas")
    assert none["total"] is None and "do not read this as a no" in none["note"]
    data = await ask(states, settings, state=["Ohio", "CA"])
    assert list(data["not_searched"]) == ["OH"] and data["total"] == 2
    states.instead["www.lni.wa.gov"] = httpx.Response(503)
    data = await ask(states, settings, state=["WA", "CA"])
    assert "Washington did not answer" in data["not_searched"]["WA"] and data["total"] == 2
    with pytest.raises(UpstreamError):
        await ask(states, settings, state="WA")


@pytest.mark.parametrize(
    ("state", "host", "reply"),
    [
        ("CA", "www.dir.ca.gov", "<html>Sign in</html>"),
        ("WA", "www.lni.wa.gov", "<html>Sign in</html>"),
        ("WA", "www.lni.wa.gov", WA.replace("ABCN00000001", "soon")),
        ("FL", "www2.myfloridalicense.com", "<html>Sign in</html>"),
        ("VA", "www.dpor.virginia.gov", "<html>Sign in</html>"),
        ("VA", "www.dpor.virginia.gov", VA.replace("04/30/2027", "April")),
        ("DE", "data.delaware.gov", "{}"),
        ("DE", "data.delaware.gov", "[]"),
        ("DE", "data.delaware.gov", '[{"other": "x"}]'),
        ("IL", "illinois-edp.data.socrata.com", "[]"),
    ],
)
async def test_a_foreign_reply_is_an_error(states, settings, state, host, reply):
    states.instead[host] = httpx.Response(200, text=reply)
    with pytest.raises(UpstreamError):
        await ask(states, settings, state=state)


@pytest.mark.parametrize("wrong", [{"state": "Atlantis"}, {"state": []}, {"company_name": "&&"}])
def test_wrong_options_are_refused(wrong):
    with pytest.raises(ValidationError):
        module.AsbestosContractorSearchInput(**wrong)


async def test_a_company_that_put_its_license_to_rest_is_not_active(states, settings):
    states.instead["www2.myfloridalicense.com"] = httpx.Response(
        200, text=FL.replace('"C","A"', '"C","I"')
    )
    data = await ask(states, settings, state="FL")
    assert [row["status"] for row in data["contractors"]] == ["Inactive"]


async def test_a_stray_quote_does_not_swallow_the_next_company(states, settings):
    row = VA.splitlines()[1]
    more = [row.replace("ELM INC", name) for name in ('"THE" OAK INC', '"FIR INC', "ASH INC")]
    states.instead["www.dpor.virginia.gov"] = httpx.Response(200, text=VA + "\n".join(more))
    data = await ask(states, settings, state="VA")
    assert data["total"] == 4 and data["contractors"][-1]["company_name"] == "ELM INC"


async def test_pin_x5_failed_lists_are_in_the_old_field_too(states, settings):
    states.instead["www.dir.ca.gov"] = httpx.Response(200, text="<p>Maintenance</p>")
    data = await ask(states, settings, state=["CA", "WA"])
    assert set(data["state_errors"]) == {"CA"} and "CA" in data["not_searched"]
    clean = await ask(states, settings, state="WA")
    assert not clean.get("state_errors")


OLD_TRADES = "business-licenses:trade_licenses.search"


async def test_pin_the_old_trade_operation(states, settings):
    found = await call(settings, states, OLD_TRADES, trade="asbestos", state="WA", status="any")
    rows = {row["company"]: row for row in found.data["licenses"]}
    assert set(rows) == {"OAK ABATEMENT LLC", "FIR DEMOLITION LLC"}
    assert rows["OAK ABATEMENT LLC"]["expires"] == "2027-12-31"
    assert rows["OAK ABATEMENT LLC"]["business_number"] == "600000002"
    assert rows["FIR DEMOLITION LLC"]["revoked"] == "2026-05-01"
    assert {one.provider for one in found.primitives} == {"business-licenses"}
    # It kept the order of the names whatever their status, so a saved offset still fits.
    assert [row["company"] for row in found.data["licenses"]] == [*sorted(rows)]
    # It compared the license number only, and a license without one is not number 0.
    for number, held in (("abcn-00000001", 1), ("600000002", 0), ("0", 0)):
        options = {"trade": "asbestos", "state": "WA", "status": "any", "license_number": number}
        assert (await call(settings, states, OLD_TRADES, **options)).data["total"] == held
    assert (await ask(states, settings, state="WA", license_number="600000002"))["total"] == 1
    active = await call(settings, states, OLD_TRADES, trade="asbestos", state="WA")
    assert active.data["not_active_left_out"] == 1 and "status to any" in active.data["note"]
    assert [row["company"] for row in active.data["licenses"]] == ["OAK ABATEMENT LLC"]


async def test_an_exact_city_or_number_says_how_many_longer_ones_hold_it(states, settings):
    lines = VA.splitlines()
    more = [
        lines[1].replace("ELM", "OAK").replace("ROANOKE", "ROANOKE SPRINGS").replace("459", "7"),
        lines[1].replace("ELM INC", "ASH INC").replace("000459", "100459"),
    ]
    states.instead["www.dpor.virginia.gov"] = httpx.Response(200, text="\n".join([*lines, *more]))
    town = await ask(states, settings, state="VA", city="Roanoke")
    assert {row["company_name"] for row in town["contractors"]} == {"ELM INC", "ASH INC"}
    assert "1 longer city names hold Roanoke and are left out" in town["note"]
    number = await ask(states, settings, state="VA", license_number="459")
    assert [row["company_name"] for row in number["contractors"]] == ["ELM INC"]
    assert "1 longer numbers hold 459 and are left out" in number["note"]


async def test_a_blank_status_in_a_list_that_gives_one_is_not_active(states, settings):
    """Florida names the status of each license. The other lists here have no column for it."""
    blank = httpx.Response(200, text=FL.replace('"0000120","C"', '"0000120",""'))
    states.instead["www2.myfloridalicense.com"] = blank
    data = await ask(states, settings, state=["FL", "DE"])
    told = {row["licensing_state"]: row["status"] for row in data["contractors"]}
    assert told == {"DE": "Active", "FL": "Unknown"}
    assert "status is Unknown for 1 of them" in data["note"]
    assert (await ask(states, settings, state="FL", active_only=True))["total"] == 0
