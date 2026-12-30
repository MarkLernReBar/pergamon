"""Offline unit and contract tests for city-demolition-permits."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.city_demolition_permits import CityDemolitionPermitsAdapter


def _make_adapter(
    settings: Settings, handler: Any
) -> tuple[CityDemolitionPermitsAdapter, HttpGateway]:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return CityDemolitionPermitsAdapter(http), http


async def test_missouri_asbestos_and_chicago_wrecking_normalize_without_emails(
    settings: Settings,
) -> None:
    mo_rows = [
        {
            "demo_project": "13369-2026",
            "demolition_contractor": "Midwest Wrecking LLC",
            "projectsite": "warehouse",
            "address": "1623 W First St",
            "city": "Joplin",
            "county": "JASPER",
            "zip": "64801",
            "presentuse": "vacant",
            "asbestostype": "Floor tile",
            "asbestos_quantity": "400 sq ft",
            "demo_date_recieved": "2026-10-30T00:00:00.000",
            "demo_start_date": "2026-11-15T00:00:00.000",
            "demo_complete": "2026-11-30T00:00:00.000",
            "comments": "Contact office@example.com for gate code",
        }
    ]
    chi_rows = [
        {
            "permit_": "B200522336",
            "permit_status": "ACTIVE",
            "permit_type": "PERMIT - WRECKING/DEMOLITION",
            "application_start_date": "2026-12-07T00:00:00.000",
            "issue_date": "2026-12-18T00:00:00.000",
            "street_number": "223",
            "street_direction": "W",
            "street_name": "OHIO ST",
            "work_description": "DEMOLITION OF 3-STORY BUILDING",
            "reported_cost": "75000",
            "contact_1_type": "CONTRACTOR-WRECKING",
            "contact_1_name": "ACME WRECKING INC",
            "contact_2_type": "OWNER",
            "contact_2_name": "PRIVATE OWNER NAME",
        }
    ]
    requested_selects: list[str] = []
    orders: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_selects.append(request.url.params.get("$select", ""))
        orders.append(request.url.params.get("$order", ""))
        if "data.mo.gov" in str(request.url):
            return httpx.Response(200, json=mo_rows)
        if "ydr8-5enu" in str(request.url):
            return httpx.Response(200, json=chi_rows)
        return httpx.Response(200, json=[])

    adapter, http = _make_adapter(settings, handler)
    try:
        mo = await call_adapter(adapter, "permits.search", {"jurisdiction": "missouri", "limit": 5})
        assert mo.data["returned"] == 1
        rec = mo.data["permits"][0]
        assert rec["jurisdiction"] == "missouri"
        assert rec["record_kind"] == "asbestos_demolition_notice"
        assert rec["contractor"] == "Midwest Wrecking LLC"
        assert rec["asbestos_info"] == "Floor tile; 400 sq ft"
        assert rec["start_date"] == "2026-11-15"
        assert "@" not in str(mo.data)
        assert "contact_person" not in requested_selects[0]
        assert "telephone" not in requested_selects[0]
        # A row without a date would otherwise stand before the newest one.
        assert orders[0] == "demo_start_date DESC NULL LAST"

        chi = await call_adapter(adapter, "permits.search", {"jurisdiction": "chicago", "limit": 5})
        crec = chi.data["permits"][0]
        assert crec["permit_number"] == "B200522336"
        assert crec["address"] == "223 W OHIO ST"
        assert crec["contractor"] == "ACME WRECKING INC"
        assert "PRIVATE OWNER NAME" not in str(chi.data)
        assert crec["estimated_cost_usd"] == 75000.0
        assert chi.primitives[0].kind == "filing"
    finally:
        await http.close()


async def test_multi_jurisdiction_state_routing_and_unsupported_state(settings: Settings) -> None:
    austin_rows = [
        {
            "permit_number": "2026-148796 BP",
            "permit_class": "R-649 Demolition",
            "permit_location": "5003 VALLEY OAK DR",
            "original_zip": "78731",
            "description": "Total demo of structure",
            "applieddate": "2026-11-01T00:00:00.000",
            "issue_date": "2026-12-01T00:00:00.000",
            "status_current": "Active",
            "total_job_valuation": "45000",
            "contractor_company_name": "Lone Star Demo LLC",
            "link": {"url": "https://abc.austintexas.gov/web/permit/1"},
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if "data.austintexas.gov" in str(request.url):
            return httpx.Response(200, json=austin_rows)
        return httpx.Response(404)

    adapter, http = _make_adapter(settings, handler)
    try:
        tx = await call_adapter(adapter, "permits.search", {"state": "TX", "limit": 5})
        assert tx.data["jurisdictions_queried"] == ["austin"]
        assert tx.data["permits"][0]["contractor"] == "Lone Star Demo LLC"
        assert tx.data["permits"][0]["record_url"] == "https://abc.austintexas.gov/web/permit/1"

        oh = await call_adapter(adapter, "permits.search", {"state": "OH", "limit": 5})
        assert oh.data["permits"] == []
        assert "No direct zero-key" in oh.data["note"]

        with pytest.raises(ValidationError):
            await call_adapter(
                adapter,
                "permits.search",
                {"issued_since": "2026-12-01", "issued_before": "2026-01-01"},
            )
    finally:
        await http.close()


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, text="<html>Blocked</html>"),
        httpx.Response(200, json={"error": True}),
        httpx.Response(503, text="busy"),
    ],
)
async def test_demolition_permits_rejects_unreadable_answers(
    settings: Settings, reply: httpx.Response
) -> None:
    adapter, http = _make_adapter(
        settings,
        lambda _req: httpx.Response(
            reply.status_code, content=reply.content, headers=reply.headers
        ),
    )
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "permits.search", {"jurisdiction": "chicago", "limit": 2})
    finally:
        await http.close()
