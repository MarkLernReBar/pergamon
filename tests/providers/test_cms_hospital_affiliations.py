"""Offline tests for CMS Hospital & Clinician Affiliations."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.cms_hospital_affiliations import (
    AFFILIATIONS_DATASET,
    HOSPITALS_DATASET,
    AffiliationSearchInput,
    CmsHospitalAffiliationsAdapter,
)

HOSPITALS = [
    {
        "facility_id": "360180",
        "facility_name": "CLEVELAND CLINIC",
        "address": "9500 EUCLID AVENUE",
        "citytown": "CLEVELAND",
        "state": "OH",
        "zip_code": "44195",
        "telephone_number": "(216) 444-2200",
        "hospital_type": "Acute Care Hospitals",
        "hospital_ownership": "Voluntary non-profit - Private",
        "hospital_overall_rating": "5",
    },
    {
        "facility_id": "100044",
        "facility_name": "CLEVELAND CLINIC MARTIN NORTH HOSPITAL",
        "address": "200 SE HOSPITAL AVE",
        "citytown": "STUART",
        "state": "FL",
        "zip_code": "34994",
        "telephone_number": "7722875200",
        "hospital_type": "Acute Care Hospitals",
        "hospital_ownership": "Voluntary non-profit - Private",
        "hospital_overall_rating": "4",
    },
]

AFFILIATIONS = [
    {
        "npi": "1003005257",
        "ind_pac_id": "4880856988",
        "provider_last_name": "PACE",
        "provider_first_name": "STANLEY",
        "provider_middle_name": "C",
        "suff": "",
        "facility_type": "Hospital",
        "facility_affiliations_certification_number": "360180",
        "facility_type_certification_number": "",
    },
    {
        "npi": "1003000126",
        "ind_pac_id": "7517003643",
        "provider_last_name": "ENKESHAFI",
        "provider_first_name": "ARDALAN",
        "provider_middle_name": "",
        "suff": "",
        "facility_type": "Hospital",
        "facility_affiliations_certification_number": "100044",
        "facility_type_certification_number": "",
    },
]


def _make_adapter(handler) -> tuple[CmsHospitalAffiliationsAdapter, HttpGateway]:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return CmsHospitalAffiliationsAdapter(http), http


def _cms_handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    params = request.url.params
    if HOSPITALS_DATASET in url:
        rows = list(HOSPITALS)
        for i in range(5):
            prop = params.get(f"conditions[{i}][property]")
            if not prop:
                break
            op = params.get(f"conditions[{i}][operator]", "=")
            val = params.get(f"conditions[{i}][value]")
            if prop == "facility_name" and val:
                needle = val.strip("%").upper()
                rows = [r for r in rows if needle in r["facility_name"].upper()]
            elif prop == "state" and val:
                rows = [r for r in rows if r["state"] == val]
            elif prop == "facility_id" and op == "IN":
                wanted = {
                    params[k]
                    for k in params
                    if k.startswith(f"conditions[{i}][value][")
                }
                rows = [r for r in rows if r["facility_id"] in wanted]
        return httpx.Response(200, json={"results": rows, "count": len(rows)})

    if AFFILIATIONS_DATASET in url:
        rows = list(AFFILIATIONS)
        for i in range(5):
            prop = params.get(f"conditions[{i}][property]")
            if not prop:
                break
            op = params.get(f"conditions[{i}][operator]", "=")
            val = params.get(f"conditions[{i}][value]")
            if prop == "npi" and val:
                rows = [r for r in rows if r["npi"] == val]
            elif prop == "provider_last_name" and val:
                needle = val.strip("%").upper()
                rows = [r for r in rows if r["provider_last_name"].upper().startswith(needle)]
            elif prop == "facility_affiliations_certification_number":
                if op == "IN":
                    wanted = {
                        params[k]
                        for k in params
                        if k.startswith(f"conditions[{i}][value][")
                    }
                    rows = [
                        r for r in rows if r["facility_affiliations_certification_number"] in wanted
                    ]
                elif val:
                    rows = [
                        r for r in rows if r["facility_affiliations_certification_number"] == val
                    ]
        return httpx.Response(200, json={"results": rows, "count": len(rows)})
    return httpx.Response(404)


async def test_search_by_npi_enriches_hospital_details() -> None:
    adapter, http = _make_adapter(_cms_handler)
    try:
        result = await call_adapter(adapter, "affiliations.search", {"npi": "1003005257"})
        assert result.data["count"] == 1
        assert result.data["total"] == 1
        affil = result.data["affiliations"][0]
        assert affil["clinician_name"] == "STANLEY C PACE"
        assert affil["facility_ccn"] == "360180"
        assert affil["hospital_name"] == "CLEVELAND CLINIC"
        assert affil["hospital_city"] == "CLEVELAND"
        assert affil["hospital_phone"] == "216-444-2200"
        assert "@" not in json.dumps(result.data)
        assert any(p.kind == "person" for p in result.primitives)
        assert any(p.kind == "organization" for p in result.primitives)
    finally:
        await http.close()


async def test_search_by_hospital_name_and_state() -> None:
    adapter, http = _make_adapter(_cms_handler)
    try:
        result = await call_adapter(
            adapter,
            "affiliations.search",
            {"hospital_name": "Cleveland Clinic", "state": "Florida"},
        )
        assert result.data["count"] == 1
        assert result.data["affiliations"][0]["npi"] == "1003000126"
        assert result.data["affiliations"][0]["hospital_state"] == "FL"
    finally:
        await http.close()


async def test_search_no_matching_hospital_returns_clean_empty() -> None:
    adapter, http = _make_adapter(_cms_handler)
    try:
        result = await call_adapter(
            adapter,
            "affiliations.search",
            {"hospital_name": "Nonexistent Hospital XYZ"},
        )
        assert result.data["affiliations"] == []
        assert result.data["total"] == 0
    finally:
        await http.close()


async def test_unreadable_payload_raises() -> None:
    adapter, http = _make_adapter(lambda req: httpx.Response(200, json={"unexpected": True}))
    try:
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, "affiliations.search", {"npi": "1003005257"})
    finally:
        await http.close()


def test_input_validation() -> None:
    with pytest.raises(ValidationError):
        AffiliationSearchInput()
    with pytest.raises(ValidationError):
        AffiliationSearchInput(npi="123")
    with pytest.raises(ValidationError):
        AffiliationSearchInput(state="XX")
    parsed = AffiliationSearchInput(state="Ohio", facility_ccn="360180")
    assert parsed.state == "OH"
    assert parsed.facility_ccn == "360180"
