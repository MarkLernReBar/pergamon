"""Offline golden-set scoreboard for Pergamon's non-API money workflows.

Runs the captured public-record fixtures through the real adapters (with mocked
HTTP transport), compares expected fields, and reports field precision plus
evidence coverage. Exit non-zero when the thresholds are missed.
"""

from __future__ import annotations

import asyncio
import gzip
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx

import pergamon.providers.nonapi as nonapi
from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.providers.nonapi import (
    ConsolidatedScreeningAdapter,
    FemaFloodAdapter,
    FemaFloodOptions,
    FmcsaCarrierOptions,
    FmcsaSaferAdapter,
    NoaaStormEventsAdapter,
    ScreeningSearchOptions,
    StormEventOptions,
    TexasComptrollerAdapter,
    TexasComptrollerOptions,
    TexasTDLRAdapter,
    TDLRLicenseOptions,
)
from pergamon.providers.snapshots import clear_snapshot_cache

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
PRECISION_FLOOR = 0.95


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _handler(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    if host == "www.tdlr.texas.gov":
        return httpx.Response(200, text=_fixture("tdlr_carrier.html").decode("utf-8"))
    if host == "comptroller.texas.gov":
        return httpx.Response(200, content=_fixture("texas_comptroller_tesla.json"))
    if host == "safer.fmcsa.dot.gov":
        return httpx.Response(200, text=_fixture("fmcsa_264184.html").decode("latin-1"))
    if host == "hazards.fema.gov":
        return httpx.Response(200, content=_fixture("fema_miami.json"))
    if host == "data.trade.gov":
        return httpx.Response(200, content=_fixture("csl_subset.csv"))
    if host == "www.ncei.noaa.gov":
        if request.url.path.rstrip("/").endswith("csvfiles"):
            body = '<a href="StormEvents_details-ftp_v1.0_d2025_c20261119.csv.gz">details</a>'
            return httpx.Response(200, text=body)
        compressed = gzip.compress(_fixture("storm_georgia.csv"))
        return httpx.Response(200, content=compressed)
    raise AssertionError(f"Unexpected fixture request: {request.url}")


async def evaluate() -> dict[str, Any]:
    clear_snapshot_cache()
    nonapi._STORM_INDEX.clear()
    nonapi._STORM_INDEX_AT = 0.0
    settings = Settings.model_construct(max_response_bytes=25_000_000)
    http = HttpGateway(settings, transport=httpx.MockTransport(_handler), resolve_dns=False)
    try:
        td = await TexasTDLRAdapter(http).execute(
            "licenses.search",
            TDLRLicenseOptions(license_type="AIRREF", name="Carrier", limit=50),
            request_id="money",
        )
        tx = await TexasComptrollerAdapter(http).execute(
            "account_status.search",
            TexasComptrollerOptions(name="Tesla", limit=100),
            request_id="money",
        )
        fm = await FmcsaSaferAdapter(http).execute(
            "carriers.get",
            FmcsaCarrierOptions(query="264184"),
            request_id="money",
        )
        fe = await FemaFloodAdapter(http).execute(
            "flood_zones.lookup",
            FemaFloodOptions(latitude=25.7617, longitude=-80.1918),
            request_id="money",
        )
        cs = await ConsolidatedScreeningAdapter(http).execute(
            "entities.search",
            ScreeningSearchOptions(query="Supachoke", limit=10),
            request_id="money",
        )
        no = await NoaaStormEventsAdapter(http).execute(
            "events.search",
            StormEventOptions(
                year=2025,
                state="Georgia",
                event_type="Thunderstorm Wind",
                limit=15,
            ),
            request_id="money",
        )
    finally:
        await http.close()

    by_provider: dict[str, dict[str, Any]] = {
        "texas-tdlr-licenses": {str(p.identifiers["license_number"]): p for p in td.primitives},
        "texas-comptroller-franchise-tax": {
            str(p.identifiers.get("taxpayer_id")): p for p in tx.primitives
        },
        "fmcsa-safer": {str(p.identifiers.get("usdot_number")): p for p in fm.primitives},
        "fema-nfhl": {
            f"{p.identifiers.get('dfirm_id')}|{p.identifiers.get('flood_zone')}": p
            for p in fe.primitives
        },
        "consolidated-screening-list": {
            "Supachoke": next((p for p in cs.primitives if "Supachoke" in p.title), None)
        },
        "noaa-storm-events": {str(p.identifiers["event_id"]): p for p in no.primitives},
    }
    results = json.loads((HERE / "records.json").read_text())["records"]
    matched_records = 0
    field_checks = 0
    field_matches = 0
    misses: list[str] = []
    workflow_records: dict[str, int] = defaultdict(int)
    for expected in results:
        provider = expected["provider"]
        primitive = by_provider.get(provider, {}).get(str(expected["key"]))
        if primitive is None:
            misses.append(f"{provider}: missing record {expected['key']}")
            continue
        matched_records += 1
        workflow_records[expected["workflow"]] += 1
        for field, value in expected["fields"].items():
            field_checks += 1
            actual = primitive.attributes.get(field)
            if str(actual) == str(value):
                field_matches += 1
            else:
                misses.append(
                    f"{provider}:{expected['key']}:{field} expected={value!r} actual={actual!r}"
                )

    primitives = [
        *td.primitives,
        *tx.primitives,
        *fm.primitives,
        *fe.primitives,
        *cs.primitives,
        *no.primitives,
    ]
    evidence = sum(
        1
        for primitive in primitives
        if primitive.id and primitive.title and (primitive.attributes or primitive.identifiers)
    )
    precision = field_matches / field_checks if field_checks else 0.0
    evidence_coverage = evidence / len(primitives) if primitives else 0.0
    report = {
        "golden_records": len(results),
        "matched_records": matched_records,
        "field_checks": field_checks,
        "field_matches": field_matches,
        "field_precision": round(precision, 4),
        "evidence_coverage": round(evidence_coverage, 4),
        "workflow_records": dict(workflow_records),
        "primitives": len(primitives),
        "misses": misses[:20],
    }
    return report


def main() -> None:
    report = asyncio.run(evaluate())
    print(json.dumps(report, indent=2))
    if (
        report["golden_records"] < 30
        or report["field_precision"] < PRECISION_FLOOR
        or report["evidence_coverage"] < 1.0
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
