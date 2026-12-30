"""EPA, CMS, FAA and SAM.gov. EPA and CMS rows are trimmed from real responses."""

from __future__ import annotations

import zipfile
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, ProviderNotConfigured
from pergamon.http import HttpGateway
from pergamon.providers import federal_registers as fr
from pergamon.providers.lakehouse import import_faa_aircraft
from pergamon.research import RecordCall, _compact

PLANT = {
    "tri_facility_id": "48184CLMCN3720S",
    "facility_name": "CUL-MAC INDUSTRIES INC",
    "street_address": "3720 S VENOY RD",
    "city_name": "WAYNE",
    "state_abbr": "MI",
    "zip_code": "48184",
    "parent_co_name": "NA",
    "standardized_parent_company": "NA",
    "fac_closed_ind": "0",
    "epa_registry_id": "110000406301",
}


async def _run(settings, build, handler, capability, options):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        return await call_adapter(build(http), capability, options)
    finally:
        await http.close()


async def test_plants_by_parent_and_chemical(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert unquote(request.url.path) == (
            "/dmapservice/tri.tri_facility/standardized_parent_company/contains/MADE"
            "/and/standardized_parent_company/contains/BRO/and/state_abbr/equals/MI/join/tri.tri_reporting_form/reporting_year/equals/2024"
            "/and/cas_chem_name/contains/nickel/sort/tri.tri_reporting_form.doc_ctrl_num:asc/1:2000/json"
        )
        chem = {"cas_chem_name": "Nickel", "reporting_year": "2024", "max_amount_of_chem": "04"}
        parent = {"standardized_parent_company": "MADE UP BROTHERS INC"}
        other = PLANT | chem | {"standardized_parent_company": "MADE BROWN INC"}
        return httpx.Response(200, json=[other, PLANT | chem | parent, PLANT | chem | parent])

    result = await _run(
        settings,
        fr.EpaPlantsAdapter,
        handler,
        "plants.search",
        {"parent": "Made Up Bros.", "state": "mi", "chemical": "nickel", "year": 2024, "limit": 1},
    )
    plant = result.data["plants"][0]
    assert plant["parent_company"] == "MADE UP BROTHERS INC"
    assert plant["parent_match"] == "same_but_ending_or_short_form"
    assert plant["address"] == "3720 S VENOY RD, WAYNE MI 48184"
    assert plant["chemicals"][0]["most_on_site_pounds"] == "10,000 to 99,999"
    assert result.page.next_cursor == "1"


async def test_plant_chemicals_uses_the_latest_year_and_keeps_short_forms(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        old = {"reporting_year": "2023", "doc_ctrl_num": "0", "cas_chem_name": "Copper"}
        nickel = {
            "reporting_year": "2025",
            "doc_ctrl_num": "1",
            "cas_chem_name": "Nickel",
            "form_type_ind": "L",
        }
        copper = nickel | {"doc_ctrl_num": "2", "cas_chem_name": "Copper", "form_type_ind": "S"}
        if "greaterThanEqual" in path:
            return httpx.Response(200, json=[old, nickel, copper])
        assert "/reporting_year/equals/2025" in path
        if "tri_release_qty" in path:
            air = [("AIR FUG", 120), ("AIR STACK", 100), ("WATER", None), ("OTH DISP", 5)]
            rows = [nickel | {"environmental_medium": m, "total_release": q} for m, q in air]
            return httpx.Response(200, json=rows)
        return httpx.Response(200, json=[copper, nickel])

    result = await _run(
        settings,
        fr.EpaPlantsAdapter,
        handler,
        "plants.chemicals",
        {"tri_facility_id": "48184CLMCN3720S"},
    )
    assert result.data["reporting_year"] == 2025
    assert result.data["years_reported"] == [2023, 2025]
    first, second = result.data["chemicals"]
    assert (first["chemical"], first["released_on_site"]) == ("Nickel", 225)
    assert first["by_route"] == {"air": 220, "land": 5}
    # No amount was reported, which is not the same as zero.
    assert second["released_on_site"] is None and second["short_form"] is True


def test_a_slash_cannot_change_the_epa_question() -> None:
    with pytest.raises(ValidationError):
        fr.PlantSearch(name="acme/or/state_abbr")


async def test_nursing_homes_compares_beds_as_numbers_on_every_page(settings) -> None:
    def home(i: int, beds: str) -> dict:
        return {
            "cms_certification_number_ccn": f"{i:06d}",
            "provider_name": f"HOME {i}",
            "state": "AL",
            "number_of_certified_beds": beds,
            "overall_rating": "",
        }

    rows = [home(i, "99") for i in range(500)] + [home(500, "124")]
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        seen.append(params["offset"])
        assert params["conditions[1][property]"] == "chain_name"
        assert params["conditions[1][value]"] == "%GENESIS%"
        start = int(params["offset"])
        return httpx.Response(200, json={"count": 501, "results": rows[start : start + 500]})

    result = await _run(
        settings,
        fr.CareCompareAdapter,
        handler,
        "nursing-homes.search",
        {"state": "AL", "chain": "Genesis", "min_beds": 100},
    )
    assert seen == ["0", "500"]
    assert (result.data["total"], result.data["nursing_homes"][0]["beds"]) == (1, 124)
    assert result.data["nursing_homes"][0]["overall_rating"] is None
    call = RecordCall(provider="cms-care-compare", capability="nursing-homes.search")
    assert _compact(call, result.primitives[0]).facts["beds"] == 124


async def test_hospital_rating(settings) -> None:
    row = {
        "facility_id": "010001",
        "facility_name": "SOUTHEAST HEALTH MEDICAL CENTER",
        "citytown": "DOTHAN",
        "state": "AL",
        "zip_code": "36301",
        "hospital_overall_rating": "4",
        "emergency_services": "Yes",
    }
    unrated = row | {"facility_id": "2", "hospital_overall_rating": "Not Available"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"count": 2, "results": [unrated, row]})

    result = await _run(
        settings, fr.CareCompareAdapter, handler, "hospitals.ratings", {"state": "AL"}
    )
    assert [h["overall_rating"] for h in result.data["hospitals"]] == [4, None]


async def test_payments_add_up_by_year_and_separate_people(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if fr._PAYMENT_YEARS[2025] not in request.url.path:
            return httpx.Response(200, json={"count": 0, "results": []})
        base = {
            "covered_recipient_npi": "1003020595",
            "covered_recipient_profile_first_name": "BARRY",
            "covered_recipient_profile_last_name": "SIMMONS",
            "number_of_transaction": "1",
            "total_amount": "104.15",
        }
        other = base | {"covered_recipient_npi": "1003020596"}
        return httpx.Response(200, json={"count": 3, "results": [base, base, other]})

    result = await _run(
        settings,
        fr.OpenPaymentsAdapter,
        handler,
        "payments.by_clinician",
        {"first_name": "Barry", "last_name": "Simmons"},
    )
    assert [c["total_usd"] for c in result.data["clinicians"]] == [208.3, 104.15]
    assert result.data["clinicians"][0]["years"] == [
        {"year": 2025, "paid_usd": 208.3, "payments": 2}
    ]


def _faa_zip(path: Path) -> Path:
    head = (
        "\ufeffN-NUMBER,SERIAL NUMBER,MFR MDL CODE,ENG MFR MDL,YEAR MFR,TYPE REGISTRANT,NAME,"
        "STREET,STREET2,CITY,STATE,ZIP CODE,CERT ISSUE DATE,TYPE AIRCRAFT,TYPE ENGINE,"
        "STATUS CODE,EXPIRATION DATE,\n"
    )

    def row(n: str, kind: str, name: str, issued: str, status: str = "V") -> str:
        return (
            f"{n} ,S1,1152015,52041,2025,{kind},{name:<50},1 MAIN ST,,DAYTON    ,OH,45402,"
            f"{issued},5,5 ,{status} ,20330131,\n"
        )

    master = head + "".join(
        [
            row("1AB", "3", 'ACME "SKY" CORP', "20260301"),
            row("2AB", "3", 'ACME "SKY" CORP', "20200301"),
            row("3AB", "1", "PRIVATE PERSON", "20260301"),
            row("4AB", "4", "TWO PEOPLE", "20260301"),
            row("5AB", "7", "SOLD LLC", "20260301", "13"),
        ]
    )
    models = "\ufeffCODE,MFR,MODEL,TYPE-ACFT,NO-SEATS,\n1152015,CESSNA    ,680A   ,5,011,\n"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("MASTER.txt", master)
        archive.writestr("ACFTREF.txt", models)
    return path


async def test_faa_import_includes_all_valid_owners(settings, tmp_path) -> None:
    pytest.importorskip("duckdb")
    receipt = import_faa_aircraft(_faa_zip(tmp_path / "a.zip"), tmp_path)
    assert receipt["row_count"] == 4
    adapter = fr.FaaAircraftAdapter(settings.model_copy(update={"lakehouse_dir": tmp_path}))
    new = await call_adapter(
        adapter,
        "aircraft.search",
        {"aircraft_class": "jet", "registered_since": "2026-01-01"},
    )
    assert new.data["total"] == 3
    by_tail = {row["tail_number"]: row for row in new.data["aircraft"]}
    jet = by_tail["N1AB"]
    assert (jet["tail_number"], jet["make"], jet["seats"]) == ("N1AB", "CESSNA", 11)
    assert jet["registered"] == "2026-03-01"
    assert by_tail["N3AB"]["owner_type"] == "individual"
    assert by_tail["N4AB"]["owner_type"] == "co-owned"
    owners = await call_adapter(adapter, "owners.search", {"state": "oh", "min_aircraft": 2})
    assert [(o["owner"], o["aircraft"], o["jets"]) for o in owners.data["owners"]] == [
        ('ACME "SKY" CORP', 2, 2)
    ]


async def test_faa_without_the_file_says_how_to_get_it(settings) -> None:
    adapter = fr.FaaAircraftAdapter(settings.model_copy(update={"lakehouse_dir": None}))
    with pytest.raises(ProviderNotConfigured, match="ReleasableAircraft.zip"):
        await call_adapter(adapter, "aircraft.search", {"owner": "acme"})


async def test_open_bids_keep_the_key_out_of_the_url(settings) -> None:
    keyed = settings.model_copy(update={"sam_api_key": "secret-key"})

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "secret-key"
        assert request.url.params["typeOfSetAside"] == "8A"
        bid = {
            "noticeId": "abc",
            "title": "Roof repair",
            "type": "Solicitation",
            "responseDeadLine": "2027-01-15T17:00:00-05:00",
            "placeOfPerformance": {"city": {"name": "Dayton"}, "state": {"code": "OH"}},
            "pointOfContact": [{"fullName": "Pat Lee", "email": "pat@agency.gov"}],
        }
        return httpx.Response(200, json={"totalRecords": 1, "opportunitiesData": [bid]})

    result = await _run(
        keyed,
        lambda http: fr.SamGovAdapter(keyed, http),
        handler,
        "opportunities.search",
        {"title": "roof", "set_aside": "8a"},
    )
    assert result.data["bids"][0]["place_of_performance"] == "Dayton, OH"
    assert "secret-key" not in result.model_dump_json()


async def test_contractor_certifications(settings) -> None:
    keyed = settings.model_copy(update={"sam_api_key": "k"})
    entity = {
        "entityRegistration": {"ueiSAM": "ABCDEFGHJKL1", "legalBusinessName": "ACME LLC"},
        "coreData": {
            "physicalAddress": {"addressLine1": "1 MAIN", "city": "DAYTON"},
            "businessTypes": {
                "businessTypeList": [{"businessTypeDesc": "Woman Owned Business"}],
                "sbaBusinessTypeList": [{"sbaBusinessTypeDesc": None}],
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"totalRecords": 1, "entityData": [entity]})

    result = await _run(
        keyed,
        lambda http: fr.SamGovAdapter(keyed, http),
        handler,
        "contractors.search",
        {"name": "acme"},
    )
    firm = result.data["contractors"][0]
    assert firm["business_types"] == ["Woman Owned Business"]
    assert firm["sba_certifications"] == []


@pytest.mark.parametrize(("key", "error"), [(None, ProviderNotConfigured), ("old", InvalidOptions)])
async def test_sam_explains_a_missing_or_refused_key(settings, key, error) -> None:
    keyed = settings.model_copy(update={"sam_api_key": key})
    with pytest.raises(error, match="PERGAMON_SAM_API_KEY"):
        await _run(
            keyed,
            lambda http: fr.SamGovAdapter(keyed, http),
            lambda _: httpx.Response(403),
            "opportunities.search",
            {},
        )
