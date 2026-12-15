from __future__ import annotations

import asyncio
import gzip
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import pergamon.providers.nonapi as nonapi
from pergamon.app import create_app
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
from pergamon.providers.snapshots import clear_snapshot_cache

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance" / "money"))
from evaluate import _fixture, evaluate  # noqa: E402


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


# ---------------------------------------------------------------------------
# Regression tests for subject and geography fit in the money workflows. The
# runner must not present records from unrelated subjects as one answer: the
# property point's state is checked against a FEMA panel identifier, screening
# rows stay tied to their queried name, and TDLR/Comptroller rows stay
# separate candidates unless a name corresponds (and even then, unresolved).
# ---------------------------------------------------------------------------


def _noaa_rows_csv() -> str:
    header = (
        "EVENT_ID,STATE,CZ_NAME,EVENT_TYPE,BEGIN_DATE_TIME,END_DATE_TIME,"
        "DEATHS_DIRECT,INJURIES_DIRECT,DAMAGE_PROPERTY,BEGIN_LAT,BEGIN_LON,WFO\n"
    )
    rows = (
        "5510001,FLORIDA,MIAMI-DADE,Thunderstorm Wind,12-MAR-25 14:30:00,"
        "12-MAR-25 15:10:00,0,0,5000,25.7617,-80.1918,MFL\n"
        "5510002,FLORIDA,BROWARD,Thunderstorm Wind,03-JUN-25 18:05:00,"
        "03-JUN-25 18:40:00,0,0,0,26.1223,-80.2124,MFL\n"
        "5510003,FLORIDA,DUVAL,Thunderstorm Wind,21-AUG-25 17:45:00,"
        "21-AUG-25 18:20:00,0,0,0,30.3322,-81.6557,JAX\n"
    )
    return header + rows


def _run(handler, payload):
    settings = Settings.model_construct()
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    ) as client:
        return client.post("/v1/workflows/run", json=payload).raise_for_status().json()


def _fema_and_noaa(csv: str):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "hazards.fema.gov":
            return httpx.Response(200, content=_fixture("fema_miami.json"))
        if request.url.host == "www.ncei.noaa.gov":
            if request.url.path.rstrip("/").endswith("csvfiles"):
                body = '<a href="StormEvents_details-ftp_v1.0_d2025_c20261119.csv.gz">details</a>'
                return httpx.Response(200, text=body)
            return httpx.Response(200, content=gzip.compress(csv.encode("latin-1")))
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    return handler


def test_property_workflow_excludes_mismatched_state_storm_rows() -> None:
    clear_snapshot_cache()
    nonapi._STORM_INDEX.clear()
    nonapi._STORM_INDEX_AT = 0.0
    report = _run(
        _fema_and_noaa(_fixture("storm_georgia.csv").decode("latin-1")),
        {
            "workflow": "property-risk",
            "inputs": {
                "latitude": 25.7617,
                "longitude": -80.1918,
                "year": 2025,
                "state": "Georgia",
            },
            "limit": 3,
        },
    )
    # The old shipped example paired the Miami point with Georgia storm rows.
    assert [row["key"] for row in report["rows"]] == ["fema-nfhl:12086C:AE:25.7617:-80.1918"]
    joined = " ".join(report["coverage"]["limitations"])
    assert "Florida" in joined and "Georgia" in joined
    assert report["coverage"]["investigations"]["storm_state_fit"] == {
        "universe": "Returned storm rows",
        "considered": 3,
        "checked": 3,
        "verified": 0,
    }
    assert report["status"] == "partial"
    # The raw Georgia rows stay in the source for review.
    georgia_titles = [record["title"] for record in report["sources"][1]["records"]]
    assert len(georgia_titles) == 3 and all("Georgia" in title for title in georgia_titles)


def test_property_workflow_links_matching_state_and_labels_statewide() -> None:
    clear_snapshot_cache()
    nonapi._STORM_INDEX.clear()
    nonapi._STORM_INDEX_AT = 0.0
    report = _run(
        _fema_and_noaa(_noaa_rows_csv()),
        {
            "workflow": "property-risk",
            "inputs": {
                "latitude": 25.7617,
                "longitude": -80.1918,
                "year": 2025,
                "state": "Florida",
            },
            "limit": 3,
        },
    )
    keys = [row["key"] for row in report["rows"]]
    assert keys[0] == "fema-nfhl:12086C:AE:25.7617:-80.1918"
    assert len(keys) == 4
    for row in report["rows"][1:]:
        link = row["links"]["point"]
        assert link["status"] == "match"
        assert "matches the state FIPS prefix of flood panel 12086C" in link["reason"]
        assert row["fields"]["point.identifiers"]["value"]["dfirm_id"] == "12086C"
        assert "Statewide Florida storm report" in row["gaps"]["scope"]
        assert "km from the point" in row["gaps"]["scope"]
    # The Miami-area event and the Jacksonville event report different distances.
    near, mid, far = (row["gaps"]["scope"] for row in report["rows"][1:])
    assert "0 km from the point" in near and " km from the point" in far
    assert near != far and mid != far
    assert report["coverage"]["investigations"]["storm_state_fit"]["verified"] == 3
    assert report["rows"][1]["fields"]["STATE"]["value"] == "FLORIDA"


def test_counterparty_workflow_keeps_unrelated_screening_hits_off_the_carrier() -> None:
    clear_snapshot_cache()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "safer.fmcsa.dot.gov":
            return httpx.Response(200, text=_fixture("fmcsa_264184.html").decode("latin-1"))
        if request.url.host == "data.trade.gov":
            return httpx.Response(200, content=_fixture("csl_subset.csv"))
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    report = _run(
        handler,
        {
            "workflow": "counterparty-risk",
            "inputs": {"carrier_usdot": "264184", "name": "Supachoke"},
        },
    )
    carrier, hit = report["rows"]
    assert carrier["fields"]["title"]["value"] == "SCHNEIDER NATIONAL CARRIERS INC"
    assert "does not correspond to this carrier's legal name" in carrier["gaps"]["screening"]
    assert "not attributed to the carrier" in hit["gaps"]["carrier"]
    assert "carrier" not in hit["links"]
    assert any(
        "does not correspond to the carrier's legal name" in note
        for note in report["coverage"]["limitations"]
    )


def test_counterparty_workflow_links_a_corresponding_name_and_marks_other_parties() -> None:
    clear_snapshot_cache()
    csv = (
        "_id,source,entity_number,type,programs,name,title,addresses,alt_names,"
        "citizenships,dates_of_birth,nationalities,places_of_birth,source_list_url,ids,remarks\n"
        "EL-77,Entity List (DTC) - Commerce Department,EL-77,Entity,,"
        'SCHNEIDER NATIONAL CARRIERS INC,,,,,,,https://example.gov/,,""\n'
        "EL-78,Entity List (DTC) - Commerce Department,EL-78,Entity,,"
        '"SCHNEIDER NATIONAL CARRIERS DE MEXICO SA DE CV",,,,,,,https://example.gov/,,""\n'
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "safer.fmcsa.dot.gov":
            return httpx.Response(200, text=_fixture("fmcsa_264184.html").decode("latin-1"))
        if request.url.host == "data.trade.gov":
            return httpx.Response(200, text=csv)
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    report = _run(
        handler,
        {
            "workflow": "counterparty-risk",
            "inputs": {"carrier_usdot": "264184", "name": "Schneider National Carriers"},
        },
    )
    by_title = {row["fields"]["title"]["value"]: row for row in report["rows"]}
    [carrier] = [
        row for row in report["rows"] if "usdot_number" in row["fields"]["identifiers"]["value"]
    ]
    same_name = by_title["SCHNEIDER NATIONAL CARRIERS INC"]
    other_party = by_title["SCHNEIDER NATIONAL CARRIERS DE MEXICO SA DE CV"]
    assert "screening" not in carrier["gaps"]
    assert same_name["links"]["carrier"]["status"] == "unresolved"
    assert same_name["fields"]["carrier.identifiers"]["value"]["usdot_number"] == "264184"
    assert other_party["links"]["carrier"]["status"] == "different"
    assert "do not correspond" in other_party["links"]["carrier"]["reason"]


def _tdlr_html() -> str:
    row = (
        "<tr><td>{number}</td><td>05/30/2027</td><td>{name}</td><td>DALLAS</td>"
        "<td>75201</td><td>DALLAS</td><td>214-555-0100</td>"
        '<td><a href="SearchResultDetail.asp?LIC={number}">detail</a></td></tr>'
    )
    rows = "".join(
        row.format(number=number, name=name)
        for number, name in (
            ("TACLA00001392C", "SMITH, JOHN (DAIKIN COMFORT TECHNOLOGIES NA INC)"),
            ("TACLA00002910C", "JONES, AMY (DAIKIN APPLIED AMERICAS INC)"),
            ("TACLA00010991C", "BROWN, LEE (ACME HEATING LLC)"),
        )
    )
    return f"<html><body>3 Records Found<table>{rows}</table></body></html>"


_COMPTROLLER_ROWS = [
    {"name": "DAIKIN COMFORT TECHNOLOGIES NA INC", "taxpayerId": "32047342185"},
    {"name": "Daikin Applied Americas Inc", "taxpayerId": "32047359901"},
    {"name": "TESLA LOUISIANA INC", "taxpayerId": "12009321865"},
]


def test_growth_workflow_keeps_distinct_firms_and_name_leads_separate() -> None:
    clear_snapshot_cache()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.tdlr.texas.gov":
            return httpx.Response(200, text=_tdlr_html())
        if request.url.host == "comptroller.texas.gov":
            return httpx.Response(200, json={"success": True, "data": _COMPTROLLER_ROWS})
        raise AssertionError(f"Unexpected publisher request: {request.url}")

    report = _run(
        handler,
        {"workflow": "growth-signals", "inputs": {"license_type": "AIRREF", "name": "Daikin"}},
    )
    by_title = {row["fields"]["title"]["value"]: row for row in report["rows"]}
    smith = by_title["SMITH, JOHN (DAIKIN COMFORT TECHNOLOGIES NA INC)"]
    tesla = by_title["TESLA LOUISIANA INC"]
    brown = by_title["BROWN, LEE (ACME HEATING LLC)"]
    # A corresponding employer/account name becomes an unresolved association.
    assert smith["links"]["comptroller"]["status"] == "unresolved"
    assert smith["fields"]["comptroller.identifiers"]["value"]["taxpayer_id"] == "32047342185"
    assert "not confirmed to be one entity" in smith["links"]["comptroller"]["reason"]
    matched_account = by_title["DAIKIN COMFORT TECHNOLOGIES NA INC"]
    assert matched_account["links"]["tdlr"]["status"] == "unresolved"
    # Everything else stays a name-only candidate with a cited reason.
    assert "identity" in tesla["gaps"] and "identity" in brown["gaps"]
    assert not tesla["links"] and not brown["links"]
    assert any("several distinct names" in note for note in report["coverage"]["limitations"])
    assert report["status"] == "partial"
