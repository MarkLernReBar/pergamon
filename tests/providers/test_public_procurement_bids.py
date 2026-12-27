"""Offline unit and contract tests for public-procurement-bids."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.public_procurement_bids import PublicProcurementBidsAdapter


def _make_adapter(
    settings: Settings, handler: Any
) -> tuple[PublicProcurementBidsAdapter, HttpGateway]:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return PublicProcurementBidsAdapter(http), http


async def test_nyc_and_la_solicitations_strip_emails_and_personal_contacts(
    settings: Settings,
) -> None:
    nyc_rows = [
        {
            "request_id": "20261217024",
            "pin": "83627Y0165",
            "short_title": "Solutions for In-Person Payments",
            "agency_name": "Finance",
            "type_of_notice_description": "Solicitation",
            "category_description": "Services",
            "selection_method_description": "Request for Information",
            "start_date": "2026-12-24T00:00:00.000",
            "end_date": "2026-12-24T00:00:00.000",
            "due_date": "2027-01-25T17:00:00.000",
            "additional_description_1": "Send questions to buyer@nyc.example.gov before deadline.",
        }
    ]
    la_rows = [
        {
            "rampid": "233667",
            "title": "RFB-IS-27200385 - COMPUTER STORAGE",
            "stagename": "Open",
            "category": "Commodity",
            "type": "RFB - Request For Bid",
            "department": "Los Angeles County",
            "bidpost": "2026-12-25T15:30:02.000",
            "closedate": "2026-12-30T20:00:00.000",
            "url": {"url": "https://www.rampla.org/s/opportunity-details?id=006Ql00000qOpEjIAK"},
        }
    ]
    selects: list[str] = []
    orders: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        selects.append(request.url.params.get("$select", ""))
        orders.append(request.url.params.get("$order", ""))
        if "data.cityofnewyork.us" in str(request.url):
            return httpx.Response(200, json=nyc_rows)
        if "data.lacity.org" in str(request.url):
            return httpx.Response(200, json=la_rows)
        return httpx.Response(200, json=[])

    adapter, http = _make_adapter(settings, handler)
    try:
        nyc = await call_adapter(
            adapter, "bids.search", {"jurisdiction": "new-york-city", "limit": 5}
        )
        assert nyc.data["returned"] == 1
        bid = nyc.data["bids"][0]
        assert bid["solicitation_id"] == "83627Y0165"
        assert bid["agency"] == "Finance"
        assert bid["notice_type"] == "solicitation"
        assert bid["due_date"] == "2027-01-25"
        assert "@" not in str(nyc.data)
        assert "email" not in selects[0]
        assert "contact_name" not in selects[0]
        assert orders[0].endswith(" DESC NULL LAST")
        assert nyc.primitives[0].kind == "document"

        la = await call_adapter(adapter, "bids.search", {"state": "CA", "limit": 5})
        assert la.data["jurisdictions_queried"] == ["los-angeles"]
        assert la.data["bids"][0]["solicitation_id"] == "233667"
        assert la.data["bids"][0]["url"].startswith("https://www.rampla.org/")
    finally:
        await http.close()


async def test_chicago_awards_and_unsupported_state_handling(settings: Settings) -> None:
    chi_rows = [
        {
            "purchase_order_contract_number": "T25270",
            "specification_number": "B69680704",
            "purchase_order_description": "REPAIR, ASPHALT EMERGENCY",
            "department": "TRANSPORTATION",
            "vendor_name": "ALLIED ASPHALT PAVING CO",
            "award_amount": "2871482",
            "approval_date": "2026-06-15T00:00:00.000",
            "start_date": "2026-07-01T00:00:00.000",
            "end_date": "2028-06-30T00:00:00.000",
            "procurement_type": "RFP",
            "contract_pdf": {"url": "https://webapps1.chicago.gov/vcsearch/1"},
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if "data.cityofchicago.org" in str(request.url):
            return httpx.Response(200, json=chi_rows)
        return httpx.Response(200, json=[])

    adapter, http = _make_adapter(settings, handler)
    try:
        res = await call_adapter(
            adapter, "bids.search", {"state": "IL", "notice_type": "award", "limit": 5}
        )
        assert res.data["jurisdictions_queried"] == ["chicago"]
        bid = res.data["bids"][0]
        assert bid["notice_type"] == "award"
        assert bid["vendor_name"] == "ALLIED ASPHALT PAVING CO"
        assert bid["estimated_value_usd"] == 2871482.0
        assert bid["end_date"] == "2028-06-30"

        tx = await call_adapter(adapter, "bids.search", {"state": "TX", "limit": 5})
        assert tx.data["bids"] == []
        assert "No direct zero-key" in tx.data["note"]

        with pytest.raises(ValidationError):
            await call_adapter(adapter, "bids.search", {"state": "Nowhere"})
    finally:
        await http.close()


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, text="<html>Sorry</html>"),
        httpx.Response(200, json={"error": True}),
        httpx.Response(503, text="busy"),
    ],
)
async def test_procurement_bids_rejects_unreadable_answers(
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
            await call_adapter(
                adapter, "bids.search", {"jurisdiction": "new-york-city", "limit": 2}
            )
    finally:
        await http.close()
