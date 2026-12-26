"""Offline tests for state-licensed asbestos contractors (CA, WA, IL, DE)."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.asbestos_contractors import (
    AsbestosContractorsAdapter,
    AsbestosContractorSearchInput,
)

CA_HTML = """<!doctype html><html><body>
<table>
  <tr>
    <th>Reg #</th><th>CSLB #</th><th>Employer/DBA</th><th>Restrictions</th>
    <th>Location</th><th>Expires</th><th>Phone</th>
  </tr>
  <tr>
    <td>930</td><td>897164</td><td>1-888-4-Abatement, Inc.</td><td>&nbsp;</td>
    <td>Rancho Cordova CA</td><td>6/18/2027</td><td>916-231-0090</td>
  </tr>
  <tr>
    <td>643</td><td>845252</td><td>A &amp; V Contractors, Inc.</td><td>Roofing only</td>
    <td>Fullerton CA</td><td>8/4/2020</td><td>714-525-3503</td>
  </tr>
</table>
</body></html>
"""

WA_HTML = """<!doctype html><html><body>
<table>
  <tr><th>Name and Location</th><th>Revocation Date</th></tr>
  <tr><td>REVOKED CO</td><td>01/01/2025</td></tr>
</table>
<table>
  <tr>
    <th>Contractor Name and Address</th>
    <th>Contact Information</th>
    <th>Certification Number and Expiration Date</th>
  </tr>
  <tr>
    <td>2 RIVERS ABATEMENT LLC<br>UBI: 605924247<br>31505 S 2200 PR SE<br>KENNEWICK, WA 99337</td>
    <td>Devon<br>509-221-8207<br>devon@tworivers.example.com</td>
    <td>ABCN00001811<br>07/18/2027</td>
  </tr>
</table>
</body></html>
"""

IL_JSON = [
    {
        "contractor_id_numb": "1828",
        "contractor_name": "06 ENVIRONMENTAL, LLC",
        "address": "100 INDUSTRIAL PKWY",
        "city": "CHICAGO",
        "state": "IL",
        "zip": "60607",
        "cert_expiration_date": "2027-07-01T00:00:00.000",
        "phone": "3125550199",
    }
]

DE_JSON = [
    {
        "name": "Shade Environmental, LLC",
        "certno": "C-221",
        "expdate": "2027-12-14T00:00:00.000",
        "address1": "623 Cutler Avenue",
        "city": "Maple Shade",
        "state": "NJ",
        "zipcode": "8052",
        "phone1": "(856) 755-0099",
        "certtype": "Class A Contractors",
    }
]


def _make_adapter(handler) -> tuple[AsbestosContractorsAdapter, HttpGateway]:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return AsbestosContractorsAdapter(http), http


def _handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "dir.ca.gov" in url:
        return httpx.Response(200, text=CA_HTML)
    if "lni.wa.gov" in url:
        return httpx.Response(200, text=WA_HTML)
    if "illinois-edp.data.socrata.com" in url:
        return httpx.Response(200, json=IL_JSON)
    if "data.delaware.gov" in url:
        return httpx.Response(200, json=DE_JSON)
    return httpx.Response(404)


async def test_all_four_states_parse_cleanly_with_zero_emails() -> None:
    adapter, http = _make_adapter(_handler)
    try:
        result = await call_adapter(adapter, "contractors.search", {"limit": 20})
        assert result.data["total"] == 5
        states = {row["licensing_state"] for row in result.data["contractors"]}
        assert states == {"CA", "WA", "IL", "DE"}
        # Zero personal or business emails emitted anywhere (even though WA HTML had one!)
        assert "@" not in json.dumps(result.data)
        for prim in result.primitives:
            assert "@" not in json.dumps(prim.model_dump(mode="json"))

        # Active-only filter drops expired CA contractor (2020-08-04)
        active = await call_adapter(
            adapter, "contractors.search", {"state": "California", "active_only": True}
        )
        assert active.data["total"] == 1
        assert active.data["contractors"][0]["company_name"] == "1-888-4-Abatement, Inc."
        assert active.data["contractors"][0]["secondary_id"] == "CSLB 897164"

        # Delaware zero-pads 4-digit NJ zip
        de = await call_adapter(adapter, "contractors.search", {"state": "DE"})
        assert de.data["contractors"][0]["zip_code"] == "08052"
    finally:
        await http.close()


async def test_unreadable_html_raises() -> None:
    adapter, http = _make_adapter(lambda req: httpx.Response(200, html="<html>Blocked</html>"))
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "contractors.search", {"state": "CA"})
    finally:
        await http.close()


def test_input_validation() -> None:
    with pytest.raises(ValidationError):
        AsbestosContractorSearchInput(state="TX")
    parsed = AsbestosContractorSearchInput(state="Washington")
    assert parsed.state == "WA"
