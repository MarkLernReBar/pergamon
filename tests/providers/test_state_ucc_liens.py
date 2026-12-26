"""Offline tests for multi-state UCC lien filings (CO, OR, CT, NYC)."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.state_ucc_liens import StateUccLiensAdapter, StateUccSearchInput


def _make_adapter(handler) -> tuple[StateUccLiensAdapter, HttpGateway]:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return StateUccLiensAdapter(http), http


def _socrata_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "data.colorado.gov/resource/8upq-58vz.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "debtorid": "100",
                    "fileid": "9001",
                    "recordstatus": "active",
                    "organizationname": "ROCKY MOUNTAIN MILLWORK LLC",
                    "address1": "100 MAIN ST",
                    "city": "DENVER",
                    "state": "CO",
                    "zipcode": "80202",
                }
            ],
        )
    if "data.colorado.gov/resource/wffy-3uut.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "fileid": "9001",
                    "transactionid": "20262001234",
                    "masterdocumentid": "20262001234",
                    "transactiontype": "Initial",
                    "filingtype": "ucc",
                    "documenttype": "UCC Financing Statement",
                    "filingdate": "2026-06-15T00:00:00.000",
                    "terminationflag": False,
                }
            ],
        )
    if "data.colorado.gov/resource/ap62-sav4.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "spid": "200",
                    "fileid": "9001",
                    "recordstatus": "active",
                    "organizationname": "KUBOTA CREDIT CORPORATION USA",
                    "city": "SUWANEE",
                    "state": "GA",
                }
            ],
        )
    if "data.colorado.gov/resource/4am6-w6u4.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "collateralid": "300",
                    "fileid": "9001",
                    "recordstatus": "active",
                    "collateraldescription": "Compact track loader SVL75",
                }
            ],
        )
    if "data.oregon.gov/resource/2kf7-i54h.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "lt_cd": "UCC",
                    "filenumber": "9123456",
                    "filing_date": "2026-08-01T00:00:00.000",
                    "secured_party": "KUBOTA CREDIT CORPORATION USA",
                    "city": "GRAPEVINE",
                    "state": "TX",
                    "image_link": {"url": "https://records.sos.state.or.us/9123456"},
                }
            ],
        )
    if "data.oregon.gov/resource/snfi-f79b.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "lien_type": "UCC",
                    "original_file_number": "9123456",
                    "file_number": "9123456",
                    "file_type": "INITIAL",
                    "filing_date": "2026-08-01T00:00:00.000",
                    "lapse_date": "2031-08-01T00:00:00.000",
                    "party_type": "DB",
                    "entity_type": "ORG",
                    "entity": "CASCADE TIMBER CO",
                    "city_descr": "PORTLAND",
                    "st_cd_txt": "OR",
                },
                {
                    "lien_type": "UCC",
                    "original_file_number": "9123456",
                    "file_number": "9123456",
                    "file_type": "INITIAL",
                    "filing_date": "2026-08-01T00:00:00.000",
                    "lapse_date": "2031-08-01T00:00:00.000",
                    "party_type": "SP",
                    "entity_type": "ORG",
                    "entity": "KUBOTA CREDIT CORPORATION USA",
                    "city_descr": "GRAPEVINE",
                    "st_cd_txt": "TX",
                },
            ],
        )
    if "data.ct.gov/resource/xfev-8smz.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "id_lien_flng_nbr": "0005512345",
                    "lien_status": "Active",
                    "tx_lien_descript": "OFS",
                    "cd_flng_type": "ORIG FIN STMT",
                    "dt_accept": "2026-09-10T00:00:00.000",
                    "dt_lapse": "2031-09-10T00:00:00.000",
                    "debtor_nm_bus": "NUTMEG EXCAVATING LLC",
                    "debtor_ad_city": "DANBURY",
                    "debtor_ad_state": "CT",
                    "sec_party_nm_bus": "KUBOTA CREDIT CORPORATION",
                }
            ],
        )
    if "data.cityofnewyork.us/resource/nbbg-wtuz.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "document_id": "2026100101253004",
                    "party_type": "1",
                    "name": "BOROUGH BUILDERS INC",
                    "city": "BROOKLYN",
                    "state": "NY",
                },
                {
                    "document_id": "2026100101253004",
                    "party_type": "2",
                    "name": "KUBOTA CREDIT CORP",
                    "city": "GRAPEVINE",
                    "state": "TX",
                },
            ],
        )
    if "data.cityofnewyork.us/resource/sv7x-dduq.json" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "document_id": "2026100101253004",
                    "crfn": "2026000317553",
                    "doc_type": "INIT",
                    "ucc_collateral": "F",
                    "recorded_datetime": "2026-11-09T00:00:00.000",
                }
            ],
        )
    return httpx.Response(404)


async def test_colorado_join_returns_debtor_secured_party_and_collateral() -> None:
    adapter, http = _make_adapter(_socrata_handler)
    try:
        result = await call_adapter(
            adapter,
            "filings.search",
            {"state": "Colorado", "debtor": "Rocky Mountain Millwork"},
        )
        assert result.data["count"] == 1
        filing = result.data["filings"][0]
        assert filing["state"] == "CO"
        assert filing["debtor"] == "ROCKY MOUNTAIN MILLWORK LLC"
        assert filing["secured_party"] == "KUBOTA CREDIT CORPORATION USA"
        assert "SVL75" in filing["collateral"]
        assert filing["filed_date"] == "2026-06-15"
        assert "@" not in json.dumps(result.data)
        assert result.primitives[0].kind == "filing"
    finally:
        await http.close()


async def test_cross_state_fanout_merges_co_or_ct_ny() -> None:
    adapter, http = _make_adapter(_socrata_handler)
    try:
        result = await call_adapter(
            adapter,
            "filings.search",
            {"secured_party": "Kubota", "limit": 10},
        )
        assert result.data["count"] == 4
        states = {row["state"] for row in result.data["filings"]}
        assert states == {"CO", "OR", "CT", "NY"}
        # Sorted newest first: NY (2026-11-09), CT (2026-09-10), OR (2026-08-01), CO (2026-06-15)
        assert [row["state"] for row in result.data["filings"]] == ["NY", "CT", "OR", "CO"]
    finally:
        await http.close()


async def test_unreadable_socrata_object_raises() -> None:
    adapter, http = _make_adapter(lambda req: httpx.Response(200, json={"error": "not a list"}))
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "filings.search", {"state": "CO", "debtor": "Acme"})
    finally:
        await http.close()


def test_input_validation() -> None:
    with pytest.raises(ValidationError):
        StateUccSearchInput()
    with pytest.raises(ValidationError):
        StateUccSearchInput(state="OH", debtor="Acme")
    parsed = StateUccSearchInput(state="New York City", debtor="Acme")
    assert parsed.state == "NY"
