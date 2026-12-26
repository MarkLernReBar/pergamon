"""Offline contract and parser tests for warn-notices across 7 state WARN feeds."""

from __future__ import annotations

import io
from datetime import datetime

import httpx
import openpyxl
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.warn_notices import WarnNoticesAdapter

TX_JSON = [
    {
        "notice_date": "2026-12-08T00:00:00.000",
        "job_site_name": "Acme Logistics West, LLC",
        "county_name": "Ellis",
        "wda_name": "North Central Texas WDA",
        "total_layoff_number": "153",
        "layoff_date": "2027-01-30T00:00:00.000",
        "city_name": "Waxahachie",
    }
]

IN_HTML = (
    "<html><body><table>"
    "<tr><th>Company</th><th>City</th><th>Affected Workers</th><th>Notice Date</th>"
    "<th>LO/CL Date</th><th>NAICS</th><th>Description</th><th>Notice Type</th></tr>"
    "<tr><td>Acme Manufacturing LLC</td><td>Elkhart</td><td>85</td><td>11/12/2026</td>"
    "<td>1/15/2027</td><td>336350</td><td>Parts</td><td>CL</td></tr>"
    "</table></body></html>"
)

MD_HTML = (
    "<html><body><table>"
    "<tr><th>Notice Date</th><th>NAICS Code</th><th>Company</th><th>Location</th>"
    "<th>Local Area</th><th>Total Employees</th><th>Effective Date</th><th>Type</th></tr>"
    "<tr><td>12/03/2026</td><td>813319</td><td>Enterprise Community Partners, Inc.</td>"
    "<td>20 Hollins Street, Suite 202 Baltimore, MD 21201</td><td>Baltimore City</td>"
    "<td>292</td><td>02/01/2027</td><td>Mass Layoff - No Recall</td></tr>"
    "</table></body></html>"
)

VA_HTML = (
    "<html><body><table>"
    "<tr><th>Company</th><th>Notice Date</th><th>Impact Date</th>"
    "<th>Employees Affected</th><th>Location</th><th>Contact Person</th>"
    "<th>Notice Type</th></tr>"
    '<tr><td><a href="/wp-content/uploads/2026/12/Acme-WARN.pdf">Acme Resorts, Inc.</a>'
    "<br>100 Beach Blvd</td><td>12/14/2026</td><td>02/07/2027</td><td>59</td>"
    "<td>Williamsburg, VA</td><td>Jane Doe jane@example.com</td><td>Layoff</td></tr>"
    "</table></body></html>"
)

WI_HTML = (
    "<html><body><table>"
    "<tr><th>Company</th><th>City</th><th>Affected Workers (Change)</th>"
    "<th>Notice Received</th><th>Original Notice Type</th><th>Layoff Begin Date</th></tr>"
    "<tr><td>LiveWire EV, LLC</td><td>Milwaukee</td><td>56</td>"
    "<td>12/21/2026</td><td>WR</td><td>2/19/2027</td></tr>"
    "</table></body></html>"
)


def _make_ca_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Detailed WARN Report "
    ws.append(["WARN REPORT - 07/01/26 to 12/21/2026"])
    ws.append(
        [
            "County/Parish",
            "Notice\nDate",
            "Processed\nDate",
            "Effective \nDate",
            "Company",
            "Layoff/\nClosure",
            "No. Of\nEmployees",
            "Address",
        ]
    )
    ws.append(
        [
            "San Mateo County",
            datetime(2026, 6, 26),
            datetime(2026, 7, 1),
            datetime(2026, 7, 29),
            "Genentech, Inc.",
            "Layoff Permanent",
            103,
            "1 DNA Way  South San Francisco CA 94080",
        ]
    )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_ia_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "2026"
    ws.append(["Iowa WARN Log", "Updated: 12-01-2026"])
    ws.append(
        [
            "Company",
            "Address",
            "City",
            "County",
            "St",
            "ZIP",
            "Notice Type",
            "Emp #",
            "Notice Date",
            "Layoff Date",
        ]
    )
    ws.append(
        [
            "CNH Industrial America LLC",
            "1930 Des Moines Ave",
            "Burlington",
            "Des Moines",
            "IA",
            "52601",
            "Closing",
            52,
            datetime(2026, 1, 20),
            datetime(2026, 4, 2),
        ]
    )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _all_states_handler():
    ca_bytes = _make_ca_xlsx()
    ia_bytes = _make_ia_xlsx()

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "data.texas.gov":
            return httpx.Response(200, json=TX_JSON)
        if host == "edd.ca.gov":
            return httpx.Response(200, content=ca_bytes)
        if host == "www.in.gov":
            return httpx.Response(200, html=IN_HTML)
        if host == "labor.maryland.gov":
            return httpx.Response(200, html=MD_HTML)
        if host in {"virginiaworks.gov", "www.virginiaworks.gov"}:
            return httpx.Response(200, html=VA_HTML)
        if host == "dwd.wisconsin.gov":
            return httpx.Response(200, html=WI_HTML)
        if host == "workforce.iowa.gov":
            return httpx.Response(200, content=ia_bytes)
        return httpx.Response(404)

    return handler


async def test_warn_notices_multi_state_and_per_state_parsing(
    settings: Settings, json_transport
) -> None:
    http = HttpGateway(settings, transport=json_transport(_all_states_handler()), resolve_dns=False)
    adapter = WarnNoticesAdapter(settings, http)
    try:
        # Search across all 7 states for "Acme" -> matches TX, IN, VA (sorted newest first).
        res = await call_adapter(
            adapter, "layoffs.search", {"company_name": "Acme", "limit": 10}
        )
        assert res.data["total_matches"] == 3
        assert res.data["unavailable_states"] == []
        notices = res.data["notices"]
        assert [n["state"] for n in notices] == ["VA", "TX", "IN"]
        # Verify VA PDF URL and zero personal contact/email leakage!
        va = notices[0]
        assert va["company"] == "Acme Resorts, Inc."
        assert va["city"] == "Williamsburg"
        assert va["employees_affected"] == 59
        assert va["source_url"] == "https://virginiaworks.gov/wp-content/uploads/2026/12/Acme-WARN.pdf"
        assert "jane@example.com" not in str(res.data)
        assert "Jane Doe" not in str(res.data)
        assert len(res.primitives) == 3
        assert all(p.kind == "event" for p in res.primitives)

        # Verify CA XLSX city extraction and full state name validation.
        res_ca = await call_adapter(adapter, "layoffs.search", {"state": "California"})
        assert res_ca.data["total_matches"] == 1
        ca = res_ca.data["notices"][0]
        assert ca["company"] == "Genentech, Inc."
        assert ca["city"] == "South San Francisco"
        assert ca["notice_date"] == "2026-06-26"
        assert ca["effective_date"] == "2026-07-29"
        assert ca["employees_affected"] == 103
        assert ca["layoff_type"] == "Layoff Permanent"

        # Verify MD, WI, IA parsers individually.
        res_md = await call_adapter(adapter, "layoffs.search", {"state": "MD"})
        assert res_md.data["notices"][0]["city"] == "Baltimore"
        assert res_md.data["notices"][0]["employees_affected"] == 292

        res_wi = await call_adapter(adapter, "layoffs.search", {"state": "WI"})
        assert res_wi.data["notices"][0]["layoff_type"] == "WARN Layoff/Closure"

        res_ia = await call_adapter(adapter, "layoffs.search", {"state": "IA"})
        assert res_ia.data["notices"][0]["city"] == "Burlington"
        assert res_ia.data["notices"][0]["employees_affected"] == 52
    finally:
        await http.close()


async def test_warn_notices_partial_outage_is_reported_and_total_outage_raises(
    settings: Settings, json_transport
) -> None:
    base = _all_states_handler()

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.in.gov":
            return httpx.Response(503)
        return base(request)

    http = HttpGateway(settings, transport=json_transport(flaky), resolve_dns=False)
    adapter = WarnNoticesAdapter(settings, http)
    try:
        res = await call_adapter(adapter, "layoffs.search", {"company_name": "Acme"})
        assert res.data["unavailable_states"] == ["IN"]
        assert res.data["total_matches"] == 2
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "layoffs.search", {"state": "IN"})
    finally:
        await http.close()


def test_warn_notices_input_validation(settings: Settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapter = WarnNoticesAdapter(settings, http)
    model = adapter.capability("layoffs.search").input_model
    with pytest.raises(ValidationError):
        model.model_validate({})
    with pytest.raises(ValidationError, match="Covered WARN states"):
        model.model_validate({"state": "OH"})


async def test_warn_notices_rejects_unreadable_tx_reply(
    settings: Settings, json_transport
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = WarnNoticesAdapter(settings, http)
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "layoffs.search", {"state": "TX"})
    finally:
        await http.close()
