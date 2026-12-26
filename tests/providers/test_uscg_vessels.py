"""Offline tests for U.S. Coast Guard CGMIX PSIX vessel register."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.uscg_vessels import UscgVesselsAdapter, VesselSearchInput

SEARCH_FORM_HTML = """<!DOCTYPE html>
<html><body>
<form method="post" action="PSIXSearch.aspx">
  <input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="VS_INITIAL" />
  <input type="hidden" name="__VIEWSTATEGENERATOR" id="__VIEWSTATEGENERATOR" value="GEN1" />
  <input type="hidden" name="__EVENTVALIDATION" id="__EVENTVALIDATION" value="EV_INITIAL" />
  <input name="TextBoxVesselName" id="TextBoxVesselName" />
  <select name="DropDownListFlag">
    <option value="ALL">ALL</option>
    <option value="176948">UNITED STATES</option>
  </select>
  <select name="DropDownListService">
    <option value="ALL">ALL</option>
    <option value="17">Towing Vessel</option>
    <option value="20">Passenger (Inspected)</option>
  </select>
</form>
</body></html>
"""

RESULTS_PAGE_1 = """<!DOCTYPE html>
<html><body>
<input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="VS_P1" />
<input type="hidden" name="__VIEWSTATEGENERATOR" id="__VIEWSTATEGENERATOR" value="GEN1" />
<input type="hidden" name="__EVENTVALIDATION" id="__EVENTVALIDATION" value="EV_P1" />
<input name="TextBoxVesselName" id="TextBoxVesselName" />
<table id="GridViewPSIX">
  <tr>
    <th>Vessel Name</th><th>Service Status</th><th>VIN</th><th>Call Sign</th>
    <th>HIN</th><th>Service</th><th>Flag</th><th>Build Year</th>
  </tr>
  <tr>
    <td>
      <a href="javascript:__doPostBack('GridViewPSIX$ctl02$ButtonDetails','')">
        ADMIRAL HORNBLOWER
      </a>
    </td>
    <td>Inactive</td><td>537656</td><td>WCY9970</td><td>&nbsp;</td>
    <td>Passenger (Inspected)</td><td>UNITED STATES</td><td>1970</td>
  </tr>
  <tr>
    <td>
      <a href="javascript:__doPostBack('GridViewPSIX$ctl03$ButtonDetails','')">
        CABARET HORNBLOWER
      </a>
    </td>
    <td>Active</td><td>529432</td><td>WDJ6184</td><td>&nbsp;</td>
    <td>Passenger (Inspected)</td><td>UNITED STATES</td><td>1970</td>
  </tr>
  <tr>
    <td colspan="8">
      <table><tr>
        <td><span>1</span></td>
        <td><a href="javascript:__doPostBack('GridViewPSIX','Page$2')">2</a></td>
      </tr></table>
    </td>
  </tr>
</table>
</body></html>
"""

RESULTS_PAGE_2 = """<!DOCTYPE html>
<html><body>
<input type="hidden" name="__VIEWSTATE" id="__VIEWSTATE" value="VS_P2" />
<input type="hidden" name="__VIEWSTATEGENERATOR" id="__VIEWSTATEGENERATOR" value="GEN1" />
<input type="hidden" name="__EVENTVALIDATION" id="__EVENTVALIDATION" value="EV_P2" />
<input name="TextBoxVesselName" id="TextBoxVesselName" />
<table id="GridViewPSIX">
  <tr>
    <th>Vessel Name</th><th>Service Status</th><th>VIN</th><th>Call Sign</th>
    <th>HIN</th><th>Service</th><th>Flag</th><th>Build Year</th>
  </tr>
  <tr>
    <td>
      <a href="javascript:__doPostBack('GridViewPSIX$ctl02$ButtonDetails','')">
        ADVENTURE HORNBLOWER
      </a>
    </td>
    <td>Active</td><td>999192</td><td>WDA3017</td><td>&nbsp;</td>
    <td>Passenger (Inspected)</td><td>UNITED STATES</td><td>1994</td>
  </tr>
</table>
</body></html>
"""


def _make_adapter(handler) -> tuple[UscgVesselsAdapter, HttpGateway]:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return UscgVesselsAdapter(http), http


def _psix_handler(posts: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=SEARCH_FORM_HTML)
        body = request.content.decode("utf-8")
        posts.append(body)
        if "Page%242" in body:
            return httpx.Response(200, text=RESULTS_PAGE_2)
        if "NOBODY999" in body:
            return httpx.Response(200, text=SEARCH_FORM_HTML)
        return httpx.Response(200, text=RESULTS_PAGE_1)

    return handler


async def test_vessel_search_paginates_and_filters_active() -> None:
    posts: list[str] = []
    adapter, http = _make_adapter(_psix_handler(posts))
    try:
        result = await call_adapter(
            adapter,
            "vessels.search",
            {
                "vessel_name": "HORNBLOWER",
                "flag": "US",
                "service": "Passenger (Inspected)",
                "active_only": True,
                "limit": 5,
            },
        )
        assert len(posts) == 2
        assert "DropDownListFlag=176948" in posts[0]
        assert "DropDownListService=20" in posts[0]
        assert result.data["count"] == 2
        names = [v["vessel_name"] for v in result.data["vessels"]]
        assert names == ["CABARET HORNBLOWER", "ADVENTURE HORNBLOWER"]
        assert result.data["vessels"][0]["build_year"] == 1970
        assert "@" not in json.dumps(result.data)
        assert all(p.kind == "entity" for p in result.primitives)
    finally:
        await http.close()


async def test_vessel_search_zero_matches_and_unknown_flag() -> None:
    adapter, http = _make_adapter(_psix_handler([]))
    try:
        empty = await call_adapter(adapter, "vessels.search", {"vessel_name": "NOBODY999"})
        assert empty.data["vessels"] == []
        assert empty.data["count"] == 0

        with pytest.raises(InvalidOptions):
            await call_adapter(
                adapter,
                "vessels.search",
                {"vessel_name": "HORNBLOWER", "flag": "ATLANTIS"},
            )
    finally:
        await http.close()


async def test_unreadable_html_raises() -> None:
    adapter, http = _make_adapter(lambda req: httpx.Response(200, html="<html>Blocked</html>"))
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "vessels.search", {"vessel_name": "HORNBLOWER"})
    finally:
        await http.close()


def test_input_validation() -> None:
    with pytest.raises(ValidationError):
        VesselSearchInput()
    with pytest.raises(ValidationError):
        VesselSearchInput(flag="UNITED STATES")
    valid = VesselSearchInput(flag="UNITED STATES", build_year=2020)
    assert valid.build_year == 2020
