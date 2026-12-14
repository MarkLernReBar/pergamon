from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.nonapi import (
    FemaFloodAdapter,
    FemaFloodOptions,
    FmcsaCarrierOptions,
    FmcsaSaferAdapter,
    TDLRLicenseOptions,
    TexasComptrollerAdapter,
    TexasComptrollerOptions,
    TexasTDLRAdapter,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance" / "money"))
from evaluate import evaluate  # noqa: E402


def test_golden_set_has_money_workflows_and_passes_thresholds() -> None:
    report = asyncio.run(evaluate())
    assert report["golden_records"] >= 30
    assert report["matched_records"] == report["golden_records"]
    assert report["field_precision"] >= 0.95
    assert report["evidence_coverage"] == 1.0
    assert set(report["workflow_records"]) == {
        "growth-signals",
        "counterparty-risk",
        "property-risk",
    }
    assert report["workflow_records"]["growth-signals"] >= 2
    assert report["workflow_records"]["counterparty-risk"] >= 2
    assert report["workflow_records"]["property-risk"] >= 2
    assert report["misses"] == []


async def test_nonapi_sources_fail_honestly_and_reject_empty_filters() -> None:
    def empty_safer(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "safer.fmcsa.dot.gov"
        return httpx.Response(200, text="<html><body>No carrier found</body></html>")

    settings = Settings.model_construct()
    http = HttpGateway(settings, transport=httpx.MockTransport(empty_safer), resolve_dns=False)
    with pytest.raises(UpstreamError):
        await FmcsaSaferAdapter(http).execute(
            "carriers.get", FmcsaCarrierOptions(query="000000"), request_id="test"
        )
    await http.close()

    def no_flood(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "hazards.fema.gov"
        return httpx.Response(200, json={"features": []})

    http = HttpGateway(settings, transport=httpx.MockTransport(no_flood), resolve_dns=False)
    result = await FemaFloodAdapter(http).execute(
        "flood_zones.lookup",
        FemaFloodOptions(latitude=0.0, longitude=0.0),
        request_id="test",
    )
    await http.close()
    assert result.data["count"] == 0 and result.primitives == []

    def no_licenses(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.tdlr.texas.gov"
        return httpx.Response(200, text="License Data Search Results. 0 Records Found")

    http = HttpGateway(settings, transport=httpx.MockTransport(no_licenses), resolve_dns=False)
    result = await TexasTDLRAdapter(http).execute(
        "licenses.search",
        TDLRLicenseOptions(license_type="AIRREF", name="NoSuchCarrier", limit=5),
        request_id="test",
    )
    await http.close()
    assert result.data["count"] == 0 and result.data["total"] == 0 and result.primitives == []


async def test_comptroller_413_returns_actionable_refinement_error() -> None:
    def too_broad(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "comptroller.texas.gov"
        return httpx.Response(
            413,
            json={
                "success": False,
                "error": "Search will return 296 entries. Please refine search by Entity Name.",
            },
        )

    settings = Settings.model_construct()
    http = HttpGateway(settings, transport=httpx.MockTransport(too_broad), resolve_dns=False)
    with pytest.raises(InvalidOptions, match="narrower search"):
        await TexasComptrollerAdapter(http).execute(
            "account_status.search",
            TexasComptrollerOptions(name="Carrier", limit=2),
            request_id="test",
        )
    await http.close()


def test_tdlr_requires_a_bounded_filter() -> None:
    with pytest.raises(ValueError):
        TDLRLicenseOptions()
    with pytest.raises(ValueError):
        TDLRLicenseOptions(license_type="AIRREF", limit=101)


def test_golden_records_are_versioned_evidence() -> None:
    payload = json.loads((ROOT / "scripts/acceptance/money/records.json").read_text())
    assert len(payload["records"]) == 42
    assert all(record["fields"] and record["workflow"] for record in payload["records"])
