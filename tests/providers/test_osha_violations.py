"""Offline contract and parser tests for osha-violations (DOL Open Data)."""

from __future__ import annotations

import asyncio
import io
import zipfile

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.osha_violations import (
    INSPECTION_ZIP_URL,
    OSHA_DETAIL_BASE,
    VIOLATION_ZIP_URL,
    OshaViolationsAdapter,
)

INSPECTION_CSV = "\n".join(
    [
        (
            "\ufeffACTIVITY_NR,ESTAB_NAME,SITE_CITY,SITE_STATE,NAICS_CODE,"
            "INSP_TYPE,OPEN_DATE,CLOSE_CASE_DATE"
        ),
        (
            "347719056,TYSON FOODS,DAKOTA CITY,NE,311611,C,"
            "2024-08-27 00:00:00+00:00,2024-12-12 00:00:00+00:00"
        ),
        "347651887,TESLA INC,FREMONT,CA,336111,A,2024-07-29 00:00:00+00:00,NaT",
        (
            "347800001,TYSON POULTRY PLANT,SPRINGDALE,AR,311615,H,"
            "2025-02-14 00:00:00+00:00,2025-03-01 00:00:00+00:00"
        ),
    ]
)

VIOLATION_CSV = "\n".join(
    [
        "\ufeffACTIVITY_NR,CITATION_ID,DELETE_FLAG,STANDARD,VIOL_TYPE,CURRENT_PENALTY",
        "347719056,01001,,19100212 A01,S,12000.00",
        "347719056,01002,,19100147 C04,S,5630.00",
        "347719056,01003,X,19100022 A01,O,9999.00",
        "347651887,01001,,19100303 G01,S,13500.00",
    ]
)


def _make_zip(filename: str, payload: str, *, compression: int = zipfile.ZIP_STORED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        zf.writestr(filename, payload.encode("utf-8"))
    return buf.getvalue()


def _range_handler(insp_zip: bytes, viol_zip: bytes):
    files = {
        INSPECTION_ZIP_URL: insp_zip,
        VIOLATION_ZIP_URL: viol_zip,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        blob = files.get(str(request.url))
        if blob is None:
            return httpx.Response(404)
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(len(blob)),
                    "Accept-Ranges": "bytes",
                    "Content-Type": "binary/octet-stream",
                },
            )
        range_hdr = request.headers.get("range")
        if range_hdr and range_hdr.startswith("bytes="):
            start_s, end_s = range_hdr.removeprefix("bytes=").split("-", 1)
            start = int(start_s)
            end = min(int(end_s), len(blob) - 1)
            chunk = blob[start : end + 1]
            return httpx.Response(
                206,
                content=chunk,
                headers={
                    "Content-Range": f"bytes {start}-{end}/{len(blob)}",
                    "Accept-Ranges": "bytes",
                },
            )
        return httpx.Response(200, content=blob)

    return handler


async def test_osha_range_zip_search_joins_violations_and_skips_deleted(
    settings: Settings, json_transport
) -> None:
    insp_zip = _make_zip("2026-12-26_chunk_6.csv", INSPECTION_CSV)
    viol_zip = _make_zip("2026-12-25_chunk_14.csv", VIOLATION_CSV)
    seen_ranges: list[str] = []

    base = _range_handler(insp_zip, viol_zip)

    def handler(request: httpx.Request) -> httpx.Response:
        if r := request.headers.get("range"):
            seen_ranges.append(r)
        return base(request)

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = OshaViolationsAdapter(settings, http)
    try:
        res = await call_adapter(
            adapter, "inspections.search", {"company_name": "Tyson", "limit": 5}
        )
        assert seen_ranges  # Verified HTTP byte-range protocol was used.
        assert res.data["total_matches"] == 2
        assert res.data["returned_count"] == 2
        rows = res.data["inspections"]
        assert isinstance(rows, list)
        top = rows[0]
        assert top["activity_nr"] == "347719056"
        assert top["establishment_name"] == "TYSON FOODS"
        assert top["city"] == "DAKOTA CITY"
        assert top["state"] == "NE"
        assert top["open_date"] == "2024-08-27"
        assert top["case_status"] == "closed"
        assert top["inspection_type"] == "Referral"
        # Deleted citation (9999.00) must be excluded; remaining two sum to 17630.0.
        assert top["violation_count"] == 2
        assert top["total_current_penalty"] == 17630.0
        assert top["source_url"] == f"{OSHA_DETAIL_BASE}347719056"
        assert "@" not in str(top)
        assert len(res.primitives) == 2
        assert res.primitives[0].kind == "observation"
        assert res.source_urls == [INSPECTION_ZIP_URL, VIOLATION_ZIP_URL]

        # Test violations_only and full state name normalization (cached catalog hit).
        res_ne = await call_adapter(
            adapter,
            "inspections.search",
            {"state": "Nebraska", "violations_only": True, "min_penalty": 10000.0},
        )
        assert res_ne.data["total_matches"] == 1
        assert res_ne.data["inspections"][0]["activity_nr"] == "347719056"
    finally:
        await http.close()


async def test_osha_deflated_whole_zip_fallback(settings: Settings, json_transport) -> None:
    insp_zip = _make_zip(
        "chunk.csv", INSPECTION_CSV, compression=zipfile.ZIP_DEFLATED
    )
    viol_zip = _make_zip(
        "vchunk.csv", VIOLATION_CSV, compression=zipfile.ZIP_DEFLATED
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == INSPECTION_ZIP_URL:
            return httpx.Response(200, content=insp_zip)
        return httpx.Response(200, content=viol_zip)

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = OshaViolationsAdapter(settings, http)
    try:
        res = await call_adapter(
            adapter, "inspections.search", {"company_name": "Tesla", "state": "CA"}
        )
        assert res.data["total_matches"] == 1
        rec = res.data["inspections"][0]
        assert rec["case_status"] == "open"
        assert rec["inspection_type"] == "Accident"
        assert rec["total_current_penalty"] == 13500.0
    finally:
        await http.close()


def test_osha_input_validation(settings: Settings) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    adapter = OshaViolationsAdapter(settings, http)
    model = adapter.capability("inspections.search").input_model
    with pytest.raises(ValidationError):
        model.model_validate({})
    with pytest.raises(ValidationError):
        model.model_validate({"state": "ZZ"})
    with pytest.raises(ValidationError):
        model.model_validate({"state": "TX", "limit": 51})


async def test_osha_rejects_unreadable_or_html_block_response(
    settings: Settings, json_transport
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, html="<html><body>Blocked</body></html>")

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = OshaViolationsAdapter(settings, http)
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "inspections.search", {"company_name": "Tyson"})
    finally:
        await http.close()


async def test_osha_multi_chunk_range_stitching_and_mixed_case(
    settings: Settings, json_transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pergamon.providers.osha_violations as osha_mod

    # Include CRLF, quoted commas, mixed case, and non-ASCII to exercise boundary stitching.
    insp_csv = "\r\n".join(
        [
            (
                "\ufeffACTIVITY_NR,ESTAB_NAME,SITE_CITY,SITE_STATE,NAICS_CODE,"
                "INSP_TYPE,OPEN_DATE,CLOSE_CASE_DATE"
            ),
            (
                '347719056,"TYSON FOODS, INC.",DAKOTA CITY,NE,311611,C,'
                "2024-08-27 00:00:00+00:00,2024-12-12 00:00:00+00:00"
            ),
            (
                '347651887,"Café Straße Bistro",FREMONT,CA,722511,A,'
                "2024-07-29 00:00:00+00:00,NaT"
            ),
            (
                "347800001,Tyson Poultry Plant,SPRINGDALE,AR,311615,H,"
                "2025-02-14 00:00:00+00:00,2025-03-01 00:00:00+00:00"
            ),
        ]
    )
    insp_zip = _make_zip("2026-12-26_chunk_6.csv", insp_csv)
    viol_zip = _make_zip("2026-12-25_chunk_14.csv", VIOLATION_CSV)

    # Force multiple small byte-range chunks that cut straight through rows and quoted fields.
    monkeypatch.setattr(osha_mod, "_RANGE_CHUNK_BYTES", 110)

    seen_ranges: list[str] = []
    base = _range_handler(insp_zip, viol_zip)

    def handler(request: httpx.Request) -> httpx.Response:
        if r := request.headers.get("range"):
            seen_ranges.append(r)
        return base(request)

    http = HttpGateway(settings, transport=json_transport(handler), resolve_dns=False)
    adapter = OshaViolationsAdapter(settings, http)
    try:
        res = await call_adapter(adapter, "inspections.search", {"company_name": "tyson"})
        assert len(seen_ranges) >= 10
        assert res.data["inspections_indexed"] == 3
        assert res.data["violations_indexed"] == 4
        assert res.data["total_matches"] == 2
        rows = res.data["inspections"]
        assert isinstance(rows, list)
        assert rows[0]["establishment_name"] == "TYSON FOODS, INC."
        assert rows[0]["violation_count"] == 2
        assert rows[0]["total_current_penalty"] == 17630.0
        assert rows[1]["establishment_name"] == "Tyson Poultry Plant"

        # Non-ASCII casefold match must work alongside ASCII uppercase fast-path rows.
        res_cafe = await call_adapter(adapter, "inspections.search", {"company_name": "STRASSE"})
        assert res_cafe.data["total_matches"] == 1
        assert res_cafe.data["inspections"][0]["activity_nr"] == "347651887"
    finally:
        await http.close()


async def test_osha_singleflight_and_cancel_shield(settings: Settings) -> None:
    insp_zip = _make_zip("2026-12-26_chunk_6.csv", INSPECTION_CSV)
    viol_zip = _make_zip("2026-12-25_chunk_14.csv", VIOLATION_CSV)
    base = _range_handler(insp_zip, viol_zip)
    started = asyncio.Event()
    release = asyncio.Event()
    probe_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal probe_calls
        if request.headers.get("range") == "bytes=0-0":
            probe_calls += 1
            started.set()
            await release.wait()
        return base(request)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = OshaViolationsAdapter(settings, http)
    try:
        first = asyncio.create_task(
            call_adapter(adapter, "inspections.search", {"company_name": "Tyson"})
        )
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        release.set()
        res_a, res_b = await asyncio.gather(
            call_adapter(adapter, "inspections.search", {"company_name": "Tyson"}),
            call_adapter(adapter, "inspections.search", {"company_name": "Tesla"}),
        )
        # Exactly one probe per ZIP (2 total) across all callers.
        assert probe_calls == 2
        assert res_a.data["total_matches"] == 2
        assert res_b.data["total_matches"] == 1
    finally:
        await http.close()
