from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import cms_quality as module
from pergamon.providers.health_records import PracticeSystem

Row = dict[str, str]
FACILITIES = "facilities.search"
CLINICIANS = "clinicians.search"
PRACTICES = "practices.search"
MEMBERS = "practice_clinicians.list"
CHAINS = "nursing_home_chains.search"
FIELDS = module._FIELDS["facilities"]


def facility(kind: str, number: str, name: str, **values: str) -> Row:
    """A published row, with every column of that kind and blanks as CMS writes them."""
    spec = FIELDS[kind]
    hospital = kind == "hospital"
    keys = module._HOSPITAL_KEYS if hospital else module._OTHER_KEYS
    blank = "" if hospital else "Not Available"
    columns = [*keys.values(), *spec["beds"]]
    columns += [column for part in ("facts", "staff", "services") for column in spec[part]]
    columns += [
        c for part in ("counts", "lists", "numbers") for v in spec[part].values() for c in v
    ]
    row = dict.fromkeys(columns, blank)
    given = {"ccn": number, "name": name, "kind": spec["type_id"], "ended": "00"}
    given |= {"street": "1 MAIN ST", "city": "SPRINGFIELD", "state": "OH", "zip": "45501"}
    given |= {"phone": "9375550100", "fax": "9375550101"}
    row |= {keys[key]: value for key, value in given.items()}
    if hospital:
        row["PRVDR_CTGRY_SBTYP_CD"] = "01"
        row["GNRL_CNTL_TYPE_CD"] = "02"
    return row | {keys.get(key, key): value for key, value in values.items()}


HOSPITALS = [
    facility(
        "hospital",
        "360001",
        "MERCY HOSPITAL",
        BED_CNT="300",
        CRTFD_BED_CNT="290",
        RN_CNT="410.5",
        PHYSN_CNT="0",
        DCTD_ER_SRVC_CD="1",
        MGNTC_RSNC_IMG_SRVC_CD="0",
        CHOW_DT="20180102",
        ACRDTN_TYPE_CD="1",
        CMPLNC_STUS_CD="B",
        FY_END_MO_DAY_CD="1231",
    ),
    facility("hospital", "360002", "ST LUKE'S MED CTR", BED_CNT="120", city="DAYTON"),
    facility(
        "hospital", "360003", "UNIV OF OHIO HEALTH", BED_CNT="900", phone="0000000000", owner="04"
    ),
    facility("hospital", "360004", "OAK COUNTY HOSPITAL", BED_CNT="25", owner="07", city="LIMA"),
    facility("hospital", "150001", "MERCY MEMORIAL", BED_CNT="80", state="IN", city="GARY"),
    facility("hospital", "150002", "ELM UNIVERSITY HEALTH", state="IN", city="ELKHART"),
    facility("hospital", "369801", "MERCY HOSPITAL", BED_CNT="0", PRVDR_CTGRY_SBTYP_CD="20"),
    facility("hospital", "36001F", "OHIO VA HOSPITAL", PRVDR_CTGRY_SBTYP_CD=""),
    facility("hospital", "360009", "CLOSED HOSPITAL", BED_CNT="50", ended="01"),
]
OTHERS = [
    facility(
        "dialysis",
        "362501",
        "ELM STREET KIDNEY CENTER",
        dlys_stn_cnt="24",
        mlt_fac_org_name="DAVITA INC",
        control_type="For Profit",
        hmdlys_srvc_sw="Yes",
        sp_home_trng_sprt_hd_sw="No",
        orgnl_prtcptn_dt="1977-09-01",
    ),
    facility("dialysis", "362502", "LAKE DIALYSIS", dlys_stn_cnt="9", mlt_fac_org_name="US RENAL"),
    facility(
        "nursing_home",
        "365001",
        "OAK MANOR",
        bed_cnt="100",
        control_type="Corporation",
        prvdr_sbtyp_id="16",
    ),
    facility("nursing_home", "365002", "CITY HOME", bed_cnt="60", control_type="City/County"),
    facility("surgery_center", "36C001", "HAND SURGERY CENTER", oprtg_room_cnt="8 6"),
    facility("home_health_agency", "367001", "HOME HELP", nrsng_srvc_cd="HS", pt_srvc_cd="NP"),
]


def member(pac: str, enrollment: str, group: str, state: str, npi: str, job: str, **v: str) -> Row:
    return {
        "Group PAC ID": pac,
        "Group Enrollment ID": enrollment,
        "Group Legal Business Name": group,
        "Group State Code": state,
        "Individual NPI": npi,
        "Individual First Name": "Pat",
        "Individual Last Name": f"Example{npi[-2:]}",
        "Individual State Code": state,
        "Individual Specialty Description": job,
        "Individual Total Employer Associations": "1",
        "Individual Enrollment ID": f"I{npi[-4:]}",
        "Individual Due Date": "TBD",
        "Record Type": "Reassignment",
        "Group Due Date": "TBD",
    } | v


ORTHO, NURSE, HEART = "Orthopedic Surgery", "Nurse Practitioner", "Cardiology"
BONES = "Buckeye Orthopaedics Inc"
_MEMBERS = [
    *(member("345000001", "O1", BONES, "OH", f"10000000{n:02}", ORTHO) for n in range(3)),
    member("345000001", "O1", BONES, "OH", "1000000003", NURSE),
    # The same surgeon in a second enrollment of the same practice counts once.
    member("345000001", "O2", BONES, "OH", "1000000000", ORTHO),
    member("345000001", "O2", BONES, "OH", "1000000004", "Physical Therapist In Private Practice"),
    *(member("9345000002", "O3", "State Health", "OH", f"20000000{n:02}", HEART) for n in range(4)),
    *(member("9345000002", "O3", "State Health", "OH", f"20000000{n:02}", ORTHO) for n in (4, 5)),
    member("9345000003", "O4", "Solo Bones Llc", "OH", "3000000000", ORTHO),
    member("345000001", "O5", BONES, "KY", "1000000000", ORTHO),
    member("9345000004", "O6", "Texas Joint Clinic Pa", "TX", "4000000000", ORTHO),
]
SIZES = {
    e: sum(r["Group Enrollment ID"] == e for r in _MEMBERS) for e in ("O1 O2 O3 O4 O5 O6".split())
}
GROUPS = [
    row | {"Group Reassignments and Physician Assistants": str(SIZES[row["Group Enrollment ID"]])}
    for row in _MEMBERS
]
ENROLLED = [
    {"ENRLMT_ID": "O1", "NPI": "1999999991", "MULTIPLE_NPI_FLAG": "N"},
    {"ENRLMT_ID": "O2", "NPI": "1999999992", "MULTIPLE_NPI_FLAG": "Y"},
    {"ENRLMT_ID": "O3", "NPI": "1999999993", "MULTIPLE_NPI_FLAG": "N"},
]


FILES = {
    "Address": "ENRLMT_ID,CITY_NAME,STATE_CD,ZIP_CD\n"
    "O1,LIMA,OH,458010001\nO1,DAYTON,OH,45402\nO2,LIMA,OH,458010002\nI9,PARMA,OH,44129\n",
    "Additional NPIs": "ENRLMT_ID,NPI\nO2,1999999994\nO2,1999999992\n",
}


def billed(npi: str, first: str, last: str, job: str, patients: int, **values: str) -> Row:
    row = dict.fromkeys(module._VOLUME_ALL, "0") | {
        "Rndrng_NPI": npi,
        "Rndrng_Prvdr_Last_Org_Name": last,
        "Rndrng_Prvdr_First_Name": first,
        "Rndrng_Prvdr_MI": "",
        "Rndrng_Prvdr_Crdntls": "M.D.",
        "Rndrng_Prvdr_Ent_Cd": "I",
        "Rndrng_Prvdr_Cntry": "US",
        "Rndrng_Prvdr_RUCA": "1",
        "Drug_Sprsn_Ind": "",
        "Med_Sprsn_Ind": "",
        "Rndrng_Prvdr_St1": "2 Elm St",
        "Rndrng_Prvdr_St2": "Ste 4",
        "Rndrng_Prvdr_City": "Saint Louis",
        "Rndrng_Prvdr_State_Abrvtn": "MO",
        "Rndrng_Prvdr_Zip5": "63101",
        "Rndrng_Prvdr_RUCA_Desc": "Metropolitan area core",
        "Rndrng_Prvdr_Type": job,
        "Rndrng_Prvdr_Mdcr_Prtcptg_Ind": "Y",
        "Tot_Benes": str(patients),
        "Tot_Srvcs": str(patients * 2),
        "Tot_Mdcr_Pymt_Amt": "1234.5",
        "Bene_Avg_Age": "",
    }
    return row | values


VOLUME = [
    billed("1000000000", "Jane", "Smith", ORTHO, 300, Rndrng_Prvdr_MI="M"),
    billed("1000000001", "John", "O'Example", ORTHO, 90, Rndrng_Prvdr_City="St. Louis"),
    billed("1000000002", "Janet", "Smithson", ORTHO, 1000, Rndrng_Prvdr_City="Joplin"),
    billed("2000000000", "Sam", "Smith", "Interventional Cardiology", 50),
    billed("2000000001", "Ana", "Example", HEART, 50),
    billed(
        "5000000000", "", "Example Labs Inc", "Clinical Laboratory", 9000, Rndrng_Prvdr_Ent_Cd="O"
    ),
]


def seen(npi: str, code: str, times: float) -> Row:
    return {"Rndrng_NPI": npi, "HCPCS_Cd": code, "Tot_Srvcs": str(times)}


SERVICES = [
    *(seen(f"10000000{n:02}", "99213", 100.0) for n in range(3)),
    seen("1000000000", "J1100", 9000.0),
    *(seen(f"20000000{n:02}", "99232", 300.0) for n in range(6)),
]


def chain(name: str, number: str, homes: str, rating: str) -> Row:
    return {
        "Chain": name,
        "Chain ID": number,
        "Number of facilities": homes,
        "Average overall 5-star rating": rating,
        "Total number of fines": "3",
        "Total amount of fines in dollars": "1200.5",
        "Total number of payment denials": "0",
    }


CHAIN_ROWS = [
    chain("National", "", "14000", "3"),
    chain("THE OAK GROUP", "10", "40", "3.2"),
    chain("ELM CARE", "11", "5", "1.4"),
    chain("NEW CARE", "12", "2", ""),
]
NAMES = {
    module._HOSPITALS.uuid: "POS File - QIES Q3 2026",
    module._OTHERS.uuid: "POS File - iQIES Q3 2026",
    module._VOLUME.uuid: "Medicare Physician & Other Practitioners - by Provider 2024",
    module._GROUPS.uuid: "Revalidation Clinic Group Practice Reassignment Dec 2026",
    module._CHAINS.uuid: "Nursing Home Chain Performance Measures Nov 2026",
}


class Cms:
    """A small copy of the CMS data service, with its silent failures as switches."""

    def __init__(self) -> None:
        self.tables: dict[str, list[Row]] = {
            module._HOSPITALS.uuid: HOSPITALS,
            module._OTHERS.uuid: OTHERS,
            module._VOLUME.uuid: VOLUME,
            module._GROUPS.uuid: GROUPS,
            module._ENROLLED.uuid: ENROLLED,
            module._CHAINS.uuid: CHAIN_ROWS,
            module._SERVICES.uuid: SERVICES,
        }
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.ignore: set[str] = set()
        self.page_cap = 5_000
        self.same: Callable[[str], str] = lambda text: text
        self.files = dict(FILES)
        self.change: Callable[[str, list[Row]], list[Row]] = lambda path, rows: rows

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.cms.gov"
        params = dict(request.url.params)
        path = request.url.path
        self.requests.append((path, params))
        if path.endswith(".csv"):
            return httpx.Response(200, text=self.files[path[1:-4]])
        uuid = next(part for part in path.split("/") if part in self.tables)
        if "dataset-resources" in path and uuid == module._ENROLLED.uuid:
            files = [
                {
                    "name": f"{name} Sub-File Q4 2026",
                    "fileSize": len(text),
                    "downloadURL": f"https://data.cms.gov/{name}.csv",
                }
                for name, text in self.files.items()
            ]
            return httpx.Response(200, json={"data": files})
        if "dataset-resources" in path:
            return httpx.Response(200, json={"data": [{"name": NAMES.get(uuid, "Notes")}]})
        table = self.tables[uuid]
        rows = (
            table if "filter" in self.ignore else [r for r in table if passes(r, params, self.same)]
        )
        if path.endswith("/stats"):
            return httpx.Response(200, json={"found_rows": len(rows), "total_rows": len(table) + 1})
        if "sort" in params and "sort" not in self.ignore:
            first, second = params["sort"].split(",")
            rows = sorted(rows, key=lambda r: (-float(r[first[1:]]), r[second]))
        start = int(params["offset"]) if "offset" in params else 0
        rows = rows[start : start + min(int(params["size"]), self.page_cap)]
        if "column" in params:
            wanted = params["column"].split(",")
            rows = [{k: r[k] for k in wanted if k in r} for r in rows]
        return httpx.Response(200, json=self.change(uuid, rows))

    def sent(self, uuid: str, ending: str = "/data") -> list[dict[str, str]]:
        return [p for path, p in self.requests if uuid in path and path.endswith(ending)]


def passes(row: Row, params: dict[str, str], same: Callable[[str], str]) -> bool:
    groups: dict[str, list[bool]] = {}
    for key, column in params.items():
        if not (found := re.fullmatch(r"filter\[(\w+)\]\[condition\]\[path\]", key)):
            continue
        base = f"filter[{found[1]}][condition]"
        have = same(row.get(column, "").upper())
        asked = [same(v.upper()) for k, v in params.items() if k.startswith(f"{base}[value]")]
        test = {
            "=": have in asked,
            "IN": have in asked,
            "<>": have not in asked,
            "CONTAINS": any(re.search(re.escape(v).replace("_", "."), have) for v in asked),
            ">=": bool(asked) and asked[0].isdigit() and float(have or 0) >= float(asked[0])
            if params[f"{base}[operator]"] == ">="
            else False,
        }[params[f"{base}[operator]"]]
        groups.setdefault(params.get(f"{base}[memberOf]", found[1]), []).append(test)
    return all(any(tests) for tests in groups.values())


@pytest.fixture
def cms() -> Cms:
    return Cms()


@pytest.fixture
async def ask(settings: Settings, cms: Cms):
    http = HttpGateway(settings, transport=httpx.MockTransport(cms), resolve_dns=False)
    adapter = module.build_adapters(settings, http)[0]

    async def run(capability: str, **options: object) -> Any:
        return await call_adapter(adapter, capability, options)

    run.adapter = adapter  # type: ignore[attr-defined]
    yield run
    await http.close()


def names(result: Any, key: str = "facilities") -> list[str]:
    return [row["name"] for row in result.data[key]]


# facilities.search


async def test_hospital_row_has_every_published_field(ask, cms) -> None:
    result = await ask(FACILITIES, facility_type="hospital", ccn="360001")
    row = result.data["facilities"][0]
    assert {k: row[k] for k in ("ccn", "name", "hospital_type", "phone", "fax", "street")} == {
        "ccn": "360001",
        "name": "MERCY HOSPITAL",
        "hospital_type": "short_term",
        "phone": "937-555-0100",
        "fax": "937-555-0101",
        "street": "1 MAIN ST",
    }
    assert (row["city"], row["state"], row["zip"]) == ("SPRINGFIELD", "OH", "45501")
    assert (row["ownership"], row["ownership_published"]) == ("nonprofit", "Private, nonprofit")
    assert (row["beds"], row["certified_beds"]) == (300, 290)
    assert row["last_ownership_change"] == "2018-01-02"
    assert row["accredited_by"] == "The Joint Commission"
    assert row["in_compliance_at_last_survey"] is False
    assert row["medicare_since"] is None
    assert row["staff"]["registered_nurses"] == 410.5
    assert row["staff"]["employed_physicians"] == 0
    assert row["staff"]["pharmacists"] is None
    assert row["services"] == ["emergency department (ER)"]
    assert "360001" in row["url"]
    assert result.data["period"] == "Q3 2026"
    assert "0 staff can mean not reported" in result.data["note"]
    item = result.primitives[0]
    assert (item.id, item.kind, item.identifiers) == (
        "cms-facility:360001",
        "organization",
        {"ccn": "360001"},
    )
    sent = cms.sent(module._HOSPITALS.uuid)[0]
    assert sent["filter[g0x0][condition][path]"] == "PRVDR_CTGRY_CD"
    assert sent["filter[g1x0][condition][value]"] == "00"


async def test_closed_sites_are_never_returned(ask) -> None:
    result = await ask(FACILITIES, facility_type="hospital", ccn="360009")
    assert (result.data["count"], result.data["total"]) == (0, 0)
    assert result.data["note"].startswith("No open site fits this search")


async def test_repeated_and_outside_hospitals_are_counted_then_shown_on_request(ask) -> None:
    result = await ask(FACILITIES, facility_type="hospital", state="Ohio")
    assert result.data["total"] == 4
    assert result.data["left_out"] == {"transplant_program": 1, "not_in_medicare": 1}
    assert "Rows left out here: 2." in result.data["note"]
    outside = await ask(FACILITIES, facility_type="hospital", hospital_type="not_in_medicare")
    assert names(outside) == ["OHIO VA HOSPITAL"]
    one = await ask(FACILITIES, facility_type="hospital", ccn="369801")
    assert one.data["total"] == 1


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ("Mercy Hospital", ["MERCY HOSPITAL"]),
        ("the mercy hospital, inc.", ["MERCY HOSPITAL"]),
        ("mercy", ["MERCY HOSPITAL", "MERCY MEMORIAL"]),
        ("St. Lukes Medical Center", ["ST LUKE'S MED CTR"]),
        ("saint luke's", ["ST LUKE'S MED CTR"]),
        ("st lukes hospital dayton", ["ST LUKE'S MED CTR"]),
        ("University of Ohio Health", ["UNIV OF OHIO HEALTH"]),
        ("mercy memorial indiana", ["MERCY MEMORIAL"]),
        ("st luke's hospitals in Dayton", ["ST LUKE'S MED CTR"]),
        ("Mercy in Gary, IN", ["MERCY MEMORIAL"]),
        ("hospitals in Lima Ohio", ["OAK COUNTY HOSPITAL"]),
        ("hospitals in Indiana", ["MERCY MEMORIAL", "ELM UNIVERSITY HEALTH"]),
        ("https://www.mercyhospital.org/about", ["MERCY HOSPITAL"]),
        # A state inside a name is part of the name, not a place to search.
        ("Univ of Indiana Health", []),
        ("Elm University Indiana", ["ELM UNIVERSITY HEALTH"]),
        ("Mercy in Paris", []),
        ("Zzyzx", []),
    ],
)
async def test_ways_to_ask_for_a_hospital(ask, query: str, found: list[str]) -> None:
    result = await ask(FACILITIES, facility_type="hospital", query=query)
    assert names(result) == found
    assert result.data["total"] == len(found)


async def test_notes_on_loose_matches(ask) -> None:
    loose = await ask(FACILITIES, facility_type="hospital", query="st lukes hospital dayton")
    assert "were left out of the search" in loose.data["note"]
    link = await ask(FACILITIES, facility_type="hospital", query="www.mercyhospital.org")
    assert "read from a web address" in link.data["note"]
    place = await ask(FACILITIES, facility_type="hospital", query="Lima")
    assert names(place) == ["OAK COUNTY HOSPITAL"]
    assert "No name fits these words" in place.data["note"]


async def test_facility_filters(ask) -> None:
    async def found(**options: object) -> list[str]:
        return names(await ask(FACILITIES, **options))

    assert await found(facility_type="hospital", state="OH", min_beds=300, max_beds=300) == [
        "MERCY HOSPITAL"
    ]
    assert await found(facility_type="hospital", ownership="government") == ["OAK COUNTY HOSPITAL"]
    assert await found(facility_type="hospital", ownership="for_profit") == ["UNIV OF OHIO HEALTH"]
    assert await found(facility_type="hospital", service="emergency") == ["MERCY HOSPITAL"]
    assert await found(facility_type="hospital", service="MRI") == []
    assert await found(facility_type="hospital", city="lima") == ["OAK COUNTY HOSPITAL"]
    assert await found(facility_type="hospital", zip="45502") == []
    assert await found(facility_type="dialysis", chain="DaVita") == ["ELM STREET KIDNEY CENTER"]
    assert await found(facility_type="dialysis", query="davita") == ["ELM STREET KIDNEY CENTER"]
    assert await found(facility_type="dialysis", min_beds=10) == ["ELM STREET KIDNEY CENTER"]
    assert await found(facility_type="nursing_home", ownership="for_profit") == ["OAK MANOR"]
    assert await found(facility_type="nursing_home", ownership="government") == ["CITY HOME"]
    assert await found(facility_type="home_health_agency", service="nursing") == ["HOME HELP"]
    assert await found(facility_type="home_health_agency", service="physical therapy") == []


async def test_other_facility_values(ask) -> None:
    dialysis = (await ask(FACILITIES, facility_type="dialysis", ccn="362501")).data["facilities"][0]
    assert (dialysis["stations"], dialysis["chain"]) == (24, "DAVITA INC")
    assert dialysis["services"] == ["in-center hemodialysis"]
    assert dialysis["medicare_since"] == "1977-09-01"
    assert dialysis["accredited_by"] is None
    home = (await ask(FACILITIES, facility_type="nursing_home", ccn="365001")).data["facilities"][0]
    assert home["certified_for"] == "Medicare and Medicaid"
    center = (await ask(FACILITIES, facility_type="surgery_center")).data["facilities"][0]
    # CMS published two numbers here. It is shown as it is and never passes a size filter.
    assert center["operating_rooms"] == "8 6"
    sized = await ask(FACILITIES, facility_type="surgery_center", min_beds=1)
    assert sized.data["total"] == 0


async def test_stand_in_phone_is_kept_with_a_label(ask) -> None:
    result = await ask(FACILITIES, facility_type="hospital", ccn="360003")
    row = result.data["facilities"][0]
    assert (row["phone"], row["phone_label"]) == ("000-000-0000", "Looks like a placeholder")
    assert "fax_label" not in row
    assert result.primitives[0].attributes["phone_label"] == "Looks like a placeholder"
    for number in (
        "9995551212", "6175551212", "7179999999", "8001234567", "7020000000", "5551234567",
        "1112223333", "2222222222",
    ):  # fmt: skip
        assert module._phone({"p": number}, "p", "fax")["fax_label"], number
    for number in ("2165550123", "2163331234"):
        assert set(module._phone({"p": number}, "p", "fax")) == {"fax"}


async def test_ended_units_carry_their_last_day(ask, cms) -> None:
    unit = {"PSYCH_UNIT_BED_CNT": "15", "PSYCH_UNIT_TRMNTN_DT": "20000204"}
    ended = facility("hospital", "360010", "ELM HOSPITAL", **unit)
    cms.tables[module._HOSPITALS.uuid] = [*HOSPITALS, ended]
    result = await ask(FACILITIES, facility_type="hospital", ccn="360010")
    row = result.data["facilities"][0]
    assert (row["psychiatric_unit_beds"], row["psychiatric_unit_ended_on"]) == (15, "2000-02-04")
    assert "its beds are an old figure" in result.data["note"]
    other = await ask(FACILITIES, facility_type="hospital", ccn="360001")
    assert "old figure" not in other.data["note"]


async def test_other_hospital_fields(ask, cms) -> None:
    more = facility(
        "hospital", "360010", "ELM HOSPITAL",
        FIPS_STATE_CD="39", FIPS_CNTY_CD="049", TOT_AFLTD_HHA_CNT="2", TOT_AFLTD_SNF_CNT="0",
        RSDNT_PGM_DNTL_SW="Y", RSDNT_PGM_ALPTHC_SW="N", CLIA_ID_NUMBER_1="36D0000001",
        ACRDTN_TYPE_CD="3", MDCD_VNDR_NUM="8.70272E+11", DCTD_ER_SRVC_CD="3",
        MGNTC_RSNC_IMG_SRVC_CD="2", SB_SW="Y",
    )  # fmt: skip
    cms.tables[module._HOSPITALS.uuid] = [more]
    result = await ask(FACILITIES, facility_type="hospital")
    row = result.data["facilities"][0]
    assert row["county_fips"] == "39049"
    assert row["related_medicare_sites"] == {"home_health_agencies": 2}
    assert row["residency_programs"] == ["dental"]
    assert row["clia_lab_numbers"] == ["36D0000001"]
    # The two code lists differ. Code 3 is DNV for a hospital.
    assert row["accredited_by"] == "DNV"
    assert row["medicaid_number_label"] == "Rounded by CMS, so not usable"
    assert row["swing_beds"] is True
    assert row["services_by_staff_and_contract"] == ["emergency department (ER)"]
    assert row["services_under_contract"] == ["MRI"]
    assert "full-time equivalents" in result.data["note"]


async def test_old_records_say_that_they_are_old(ask) -> None:
    result = await ask(FACILITIES, facility_type="hospital", hospital_type="not_in_medicare")
    assert "Most date from 1991" in result.data["note"]
    assert "certifies" not in result.data["note"]


async def test_places_with_several_names(ask, cms) -> None:
    cms.tables[module._HOSPITALS.uuid] = [
        facility("hospital", "330001", "ELM HOSPITAL", city="NEW YORK", state="NY"),
        facility("hospital", "090001", "OAK HOSPITAL", city="WASHINGTON", state="DC"),
        facility("hospital", "390001", "FIR HOSPITAL", city="FORT WASHINGTON", state="PA"),
    ]
    for options, found in (
        ({"city": "NYC"}, ["ELM HOSPITAL"]),
        ({"city": "New York City"}, ["ELM HOSPITAL"]),
        ({"city": "New York"}, ["ELM HOSPITAL"]),
        ({"query": "hospitals in New York City"}, ["ELM HOSPITAL"]),
        ({"query": "NYC hospitals"}, ["ELM HOSPITAL"]),
        ({"query": "largest hospitals in New York"}, ["ELM HOSPITAL"]),
        ({"city": "Washington DC"}, ["OAK HOSPITAL"]),
        ({"city": "Washington, D.C."}, ["OAK HOSPITAL"]),
        ({"city": "Washington DC", "state": "PA"}, []),
        ({"city": "Fort Washington"}, ["FIR HOSPITAL"]),
        ({"city": "Ft Washington, Pennsylvania"}, ["FIR HOSPITAL"]),
    ):
        result = await ask(FACILITIES, facility_type="hospital", **options)
        assert names(result) == found, options


async def test_chain_also_reads_the_site_name(ask, cms) -> None:
    more = [
        facility("dialysis", "362503", "DAVITA ELM", mlt_fac_org_name="Total Renal"),
        facility("dialysis", "362504", "OAK KIDNEY", mlt_fac_org_name="Total Renal"),
    ]
    cms.tables[module._OTHERS.uuid] = [*OTHERS, *more]
    result = await ask(FACILITIES, facility_type="dialysis", chain="DaVita")
    assert names(result) == ["DAVITA ELM", "ELM STREET KIDNEY CENTER"]
    assert "only in their own name: 1." in result.data["note"]


async def test_unclear_owners_are_counted(ask, cms) -> None:
    more = facility("dialysis", "362503", "OAK KIDNEY", control_type="Other")
    cms.tables[module._OTHERS.uuid] = [*OTHERS[:1], more]
    result = await ask(FACILITIES, facility_type="dialysis", ownership="for_profit")
    assert names(result) == ["ELM STREET KIDNEY CENTER"]
    assert result.data["unclear_ownership"] == 1
    assert "no clear owner type: 1." in result.data["note"]


@pytest.mark.parametrize("value", ["", "Not Available", "NOT APPLICABLE", "not applicable"])
def test_blank_words_are_null(value: str) -> None:
    assert module._known({"x": value}, "x") is None


@pytest.mark.parametrize(
    ("value", "offered"),
    [("1", True), ("2", True), ("3", True), ("Yes", True), ("0", False), ("4", False),
     ("FALSE", False), ("No", False), ("NP", False), ("", False)],
)  # fmt: skip
def test_what_counts_as_an_offered_service(value: str, offered: bool) -> None:
    assert module._services({"x": value}, {"x": "MRI"})["services"] == (["MRI"] if offered else [])


async def test_wrong_service_lists_the_choices(ask) -> None:
    with pytest.raises(InvalidOptions, match="home hemodialysis"):
        await ask(FACILITIES, facility_type="dialysis", service="valet parking")
    with pytest.raises(InvalidOptions, match="no services for portable_xray"):
        await ask(FACILITIES, facility_type="portable_xray", service="xray")


async def test_facility_paging_reaches_the_last_row_once(ask) -> None:
    seen: list[str] = []
    cursor: str | None = "0"
    while cursor is not None:
        result = await ask(FACILITIES, facility_type="hospital", limit=2, offset=int(cursor))
        assert result.page.total == result.data["total"] == 6
        seen += [row["ccn"] for row in result.data["facilities"]]
        cursor = result.page.next_cursor
    assert len(seen) == len(set(seen)) == 6
    past = await ask(FACILITIES, facility_type="hospital", offset=50)
    assert (past.data["count"], past.data["total"], past.page.next_cursor) == (0, 6, None)
    assert "past the end" in past.data["note"]


async def test_directory_is_read_in_pages_and_kept(ask, cms, monkeypatch) -> None:
    monkeypatch.setattr(ask.adapter, "_page_rows", 3)
    await ask(FACILITIES, facility_type="hospital")
    await ask(FACILITIES, facility_type="hospital", state="IN")
    assert [p["offset"] for p in cms.sent(module._HOSPITALS.uuid)] == ["0", "3", "6"]


# clinicians.search


async def test_clinician_row(ask, cms) -> None:
    result = await ask(CLINICIANS, npi="1000000000", include_details=True)
    row = result.data["clinicians"][0]
    assert (row["name"], row["credentials"], row["specialty"]) == ("Jane M Smith", "M.D.", ORTHO)
    assert (row["street"], row["city"], row["state"]) == ("2 Elm St, Ste 4", "Saint Louis", "MO")
    assert "can be a home" in row["address_label"]
    assert (row["medicare_patients"], row["services"]) == (300, 600)
    assert row["medicare_paid_usd"] == 1234.5
    assert row["patient_mix"]["average_age"] is None
    assert row["patients_with_condition_percent"]["diabetes"] == 0
    assert row["practices"] == [
        {"name": BONES, "pac_id": "0345000001", "state": "OH"},
        {"name": BONES, "pac_id": "0345000001", "state": "KY"},
    ]
    assert (result.data["year"], result.data["period"]) == (2024, "2024")
    assert "Original Medicare only" in result.data["note"]
    person = result.primitives[0]
    assert (person.id, person.kind, person.roles) == ("npi:1000000000", "person", [ORTHO])
    plain = await ask(CLINICIANS, npi="1000000000")
    assert "patient_mix" not in plain.data["clinicians"][0]


async def test_hidden_parts_are_explained(ask, cms) -> None:
    hidden = {"Drug_Sprsn_Ind": "*", "Med_Sprsn_Ind": "#", "Bene_Feml_Cnt": "40"}
    row = billed("1000000009", "Kim", "Example", HEART, 79, **hidden, Bene_Male_Cnt="39")
    cms.tables[module._VOLUME.uuid] = [row]
    result = await ask(CLINICIANS, state="MO", include_details=True)
    shown = result.data["clinicians"][0]
    assert shown["drug_services_hidden"] == "Fewer than 11 patients"
    assert "cannot be worked out" in shown["other_services_hidden"]
    assert (shown["patient_mix"]["female"], shown["patient_mix"]["male"]) == (40, 39)
    assert (shown["country"], shown["ruca_code"]) == ("US", "1")
    assert "75 means 75 or more" in result.data["note"]
    plain = await ask(CLINICIANS, state="MO")
    assert "75 means" not in plain.data["note"]


async def test_sort_by_services(ask, cms) -> None:
    cms.tables[module._VOLUME.uuid] = [
        billed("1000000001", "Ana", "Example", HEART, 20, Tot_Srvcs="900"),
        billed("1000000002", "Kim", "Example", HEART, 50, Tot_Srvcs="60"),
    ]
    for options in ({"state": "MO"}, {"name": "Example"}):
        result = await ask(CLINICIANS, sort_by="services", **options)
        assert names(result, "clinicians") == ["Ana Example", "Kim Example"]


async def test_specialties_of_companies(ask, cms) -> None:
    result = await ask(CLINICIANS, specialty="lab")
    assert names(result, "clinicians") == ["Example Labs Inc"]
    assert result.data["kind_searched"] == "organization"
    person = await ask(CLINICIANS, specialty="lab", kind="person")
    assert person.data["total"] == 0
    assert "Set kind to organization to find Clinical Laboratory" in person.data["note"]
    assert (await ask(CLINICIANS, npi="5000000000")).data["total"] == 1
    with pytest.raises(InvalidOptions, match="no Neonatology"):
        await ask(CLINICIANS, specialty="neonatology")


async def test_specialty_and_place_as_a_name(ask) -> None:
    result = await ask(CLINICIANS, name="cardiologist in St Louis")
    assert {row["npi"] for row in result.data["clinicians"]} == {"2000000000", "2000000001"}
    assert HEART in result.data["specialties_searched"]


@pytest.mark.parametrize(
    ("name", "npis"),
    [
        ("Patrick Do", ["1"]),
        ("Do, Patrick", ["1"]),
        ("Dr. Patrick Do, MD", ["1"]),
        ("Patrick Do, DO", ["1"]),
        ("Dr. Do", ["1", "3"]),
        # A whole word comes before a joined one.
        ("An Do", ["3", "4"]),
        ("Patrick Elm DO", ["2"]),
        ("Patrick Elm, D.O.", ["2"]),
        ("Patrick Elm Ph.D.", ["2"]),
    ],
)
async def test_do_is_a_surname_and_a_degree(ask, cms, name: str, npis: list[str]) -> None:
    cms.tables[module._VOLUME.uuid] = [
        billed("1", "Patrick", "Do", HEART, 90),
        billed("2", "Patrick", "Elm", HEART, 80),
        billed("3", "An", "Do", HEART, 20),
        billed("4", "Kim", "Ando", HEART, 70),
    ]
    result = await ask(CLINICIANS, name=name)
    assert [row["npi"] for row in result.data["clinicians"]] == npis


async def test_ignored_titles_are_named(ask) -> None:
    result = await ask(CLINICIANS, name="Dr. Jane Smith, MD")
    assert "not searched: MD, DR." in result.data["note"]
    assert "not searched" not in (await ask(CLINICIANS, name="Jane Smith")).data["note"]


async def test_two_surnames(ask, cms) -> None:
    cms.tables[module._VOLUME.uuid] = [
        billed("1", "Maria", "Tarin-Lopez", HEART, 900, Rndrng_Prvdr_MI="G"),
        billed("2", "Maria", "Garcia-Lopez", HEART, 20),
        billed("3", "Mary", "Jones", HEART, 20, Rndrng_Prvdr_MI="S"),
    ]

    async def found(name: str) -> list[str]:
        result = await ask(CLINICIANS, name=name)
        assert ("They come last" in result.data["note"]) == (name == "Maria Garcia Lopez")
        return [row["npi"] for row in result.data["clinicians"]]

    assert await found("Maria Garcia Lopez") == ["2", "1"]
    assert await found("Maria Garcia-Lopez") == ["2"]
    assert await found("Mary Smith-Jones") == []


async def test_clinician_filters_reach_cms(ask, cms) -> None:
    result = await ask(
        CLINICIANS, specialty="orthopedic surgeons", state="Missouri", city="St. Louis",
        min_patients=100, min_services=500,
    )  # fmt: skip
    assert names(result, "clinicians") == ["Jane M Smith"]
    assert result.data["specialties_searched"] == [ORTHO]
    sent = cms.sent(module._VOLUME.uuid)[0]
    assert sent["sort"] == "-Tot_Benes,Rndrng_NPI"
    cities = {v for k, v in sent.items() if k.startswith("filter[g3x0][condition][value]")}
    assert {"SAINT LOUIS", "ST LOUIS", "ST. LOUIS"} <= cities
    assert sent["filter[g4x][condition][operator]"] == ">="
    both = await ask(CLINICIANS, specialty=ORTHO, city="Saint Louis")
    assert both.data["total"] == 2


async def test_a_family_of_specialties(ask) -> None:
    result = await ask(CLINICIANS, specialty="heart doctors")
    # Equal sizes are ordered by NPI, so that pages do not overlap.
    assert [r["npi"] for r in result.data["clinicians"]] == ["2000000000", "2000000001"]
    assert "Interventional Cardiology" in result.data["specialties_searched"]


@pytest.mark.parametrize(
    ("name", "npis"),
    [
        ("Smith", ["1000000000", "2000000000"]),
        ("Dr. Jane Smith, MD", ["1000000000"]),
        ("Smith, Jane", ["1000000000"]),
        ("Jane Marie Smith", ["1000000000"]),
        ("Jane Quinn Smith", []),
        ("A Smith", []),
        ("John OExample", ["1000000001"]),
        ("John O'Example", ["1000000001"]),
        ("Jane Smith in Saint Louis, MO", ["1000000000"]),
        ("Jane Smith in Ohio", []),
        ("Example Labs", []),
    ],
)
async def test_clinician_names(ask, name: str, npis: list[str]) -> None:
    result = await ask(CLINICIANS, name=name)
    assert [row["npi"] for row in result.data["clinicians"]] == npis
    assert result.data["total"] == len(npis)
    if not npis:
        assert result.data["note"].startswith("No clinician in this file fits")


async def test_billing_organizations(ask) -> None:
    result = await ask(CLINICIANS, name="Example Labs, Inc.", kind="organization")
    assert names(result, "clinicians") == ["Example Labs Inc"]
    assert "address_label" not in result.data["clinicians"][0]
    assert result.primitives[0].kind == "organization"


async def test_clinician_paging(ask, cms) -> None:
    first = await ask(CLINICIANS, state="MO", limit=3)
    last = await ask(CLINICIANS, state="MO", limit=3, offset=3)
    assert (first.data["total"], first.page.next_cursor) == (5, "3")
    assert (last.data["count"], last.page.next_cursor) == (2, None)
    seen = [row["npi"] for page in (first, last) for row in page.data["clinicians"]]
    assert seen == ["1000000002", "1000000000", "1000000001", "2000000000", "2000000001"]
    named = await ask(CLINICIANS, name="Smith", limit=1, offset=1)
    assert [row["npi"] for row in named.data["clinicians"]] == ["2000000000"]
    assert (named.data["total"], named.page.next_cursor) == (2, None)


# practices.search


async def test_practice_row_counts_each_clinician_once(ask) -> None:
    result = await ask(PRACTICES, specialty="orthopedic", state="Ohio")
    assert names(result, "practices") == [BONES, "Solo Bones Llc"]
    row = result.data["practices"][0]
    assert (row["pac_id"], row["state"], row["clinicians"]) == ("0345000001", "OH", 5)
    assert (row["physicians"], row["in_asked_specialty"]) == (3, 3)
    assert row["main_specialty"] == ORTHO
    assert row["clinicians_by_specialty"] == {ORTHO: 3, NURSE: 1, "Physical Therapist": 1}
    assert (row["group_npis"], row["has_other_npis"]) == (["1999999991", "1999999992"], True)
    assert row["other_npis"] == ["1999999994"]
    assert (row["location_count"], row["locations"]) == (2, ["DAYTON, OH 45402", "LIMA, OH 45801"])
    assert row["enrollment_ids"] == ["O1", "O2"]
    assert row["medicare_renewal_due"] == []
    assert result.data["mixed_practices"] == 1
    assert "such as State Health" in result.data["note"]
    assert result.data["period"] == "Dec 2026"
    assert result.primitives[0].id == "cms-practice:0345000001:OH"


async def test_sizes_in_all_states(ask, cms) -> None:
    more = member("345000001", "O5", BONES, "KY", "1000000009", NURSE)
    cms.tables[module._GROUPS.uuid] = [
        row
        | (
            {"Group Reassignments and Physician Assistants": "2"}
            if row["Group State Code"] == "KY"
            else {}
        )
        for row in [*GROUPS, more]
    ]
    for options in ({"state": "OH"}, {"query": "Buckeye"}, {"npi": "1000000000"}):
        row = (await ask(PRACTICES, **options)).data["practices"]
        row = next(r for r in row if r["name"] == BONES and r["state"] == "OH")
        # One surgeon works in both states and counts once.
        assert (row["clinicians"], row["clinicians_all_states"]) == (5, 6), options
        assert (row["physicians"], row["physicians_all_states"]) == (3, 3)
        assert row["states"] == ["KY", "OH"]

    async def total(**options: object) -> int:
        return (await ask(PRACTICES, query="Buckeye", **options)).data["total"]

    assert await total(min_clinicians=6) == 2
    assert await total(min_clinicians=7) == 0
    assert await total(min_clinicians=6, state="OH") == 0
    assert "do not add up the rows" in (await ask(PRACTICES, state="OH")).data["note"]


@pytest.mark.parametrize("digits", ["9", ""])
async def test_a_practice_is_read_once_when_the_list_fills_several_requests(
    ask, cms, digits: str
) -> None:
    """CMS answers to an ID with and without leading zeros, so a split pair came back twice."""
    size = {"Group Reassignments and Physician Assistants": "1"}
    rows = []
    for n in range(80):
        pac = f"{digits}{900000000 + n}"
        npi = f"50000{n:05}"
        rows.append(member(pac, f"A{n}", f"Elm Kidney {n:02}", "VT", npi, "Nephrology") | size)
        rows.append(member(pac, f"B{n}", f"Elm Kidney {n:02}", "ME", npi, "Nephrology") | size)
    cms.tables[module._GROUPS.uuid] = rows
    # The mock compares text. The real service also takes the padded form for the same practice.
    cms.same = lambda text: text.lstrip("0")
    result = await ask(PRACTICES, state="VT", specialty="nephrology", limit=100)
    assert result.data["count"] == 80
    assert {row["clinicians_all_states"] for row in result.data["practices"]} == {1}
    assert {tuple(row["states"]) for row in result.data["practices"]} == {("ME", "VT")}


def _clinic(pac: str, name: str, start: int, people: int, job: str = "Internal Medicine"):
    size = {"Group Reassignments and Physician Assistants": str(people)}
    return [member(pac, f"O{pac}", name, "VT", str(start + n), job) | size for n in range(people)]


async def test_where_a_primary_care_group_sees_patients(ask, cms) -> None:
    cms.tables[module._GROUPS.uuid] = [
        *_clinic("11", "Elm Family Doctors", 6_100_000_000, 3),
        *_clinic("12", "Ward Doctors", 6_200_000_000, 3),
        *_clinic("13", "Elder Rounds", 6_300_000_000, 2),
        *_clinic("14", "Quick Doctors", 6_400_000_000, 2),
        *_clinic("15", "Oak Urgent Care", 6_500_000_000, 2),
        *_clinic("16", "Quiet Clinic", 6_600_000_000, 2),
    ]
    cms.tables[module._SERVICES.uuid] = [
        # Two people in the office and one with fewer visits in a hospital.
        seen("6100000000", "99213", 300),
        seen("6100000000", "99203", 20),
        seen("6100000000", "G0439", 60),
        seen("6100000001", "99214", 200),
        seen("6100000002", "99232", 280),
        *(seen(f"620000000{n}", "99223", 400) for n in range(3)),
        seen("6200000000", "99213", 90),
        *(seen(f"630000000{n}", "99309", 400) for n in range(2)),
        *(seen(f"640000000{n}", code, 200) for n in range(2) for code in ("99203", "99213")),
    ]
    marked = await ask(PRACTICES, state="VT", specialty="primary care")
    found = {row["name"]: row["main_setting"] for row in marked.data["practices"]}
    assert found == {
        "Elm Family Doctors": "office",
        "Ward Doctors": "hospital",
        "Elder Rounds": "nursing_home",
        "Quick Doctors": "urgent_care",
        "Oak Urgent Care": "urgent_care",
        "Quiet Clinic": None,
    }
    first = next(r for r in marked.data["practices"] if r["name"] == "Elm Family Doctors")
    assert first["visits"]["clinicians_by_main_setting"] == {"office": 2, "hospital": 1}
    assert first["visits"]["visit_shares"] == {"office": 0.65, "hospital": 0.35}
    assert first["visits"]["new_patient_share_of_office_visits"] == 0.04
    assert first["visits"]["yearly_checkups_per_office_visit"] == 0.12
    assert (
        "In 4 of these 6 rows the clinicians do not mainly work in an office"
        in (marked.data["note"])
    )
    office = await ask(PRACTICES, state="VT", specialty="primary care", setting="office")
    assert [r["name"] for r in office.data["practices"]] == ["Elm Family Doctors", "Quiet Clinic"]
    assert (
        "setting left out 4 practices that do not mainly work there. 1 have no visit figures"
        in (office.data["note"])
    )
    ward = await ask(PRACTICES, state="VT", specialty="primary care", setting="hospital")
    assert [r["name"] for r in ward.data["practices"]] == ["Ward Doctors"]
    plain = await ask(PRACTICES, state="VT")
    assert "main_setting" not in plain.data["practices"][0]


async def test_the_largest_share_of_visits_names_the_setting(ask, cms) -> None:
    cms.tables[module._GROUPS.uuid] = [
        *_clinic("11", "Two Desks And A Ward", 6_100_000_000, 3),
        *_clinic("12", "Night Rounds", 6_200_000_000, 3),
        *_clinic("13", "Half And Half", 6_300_000_000, 2),
        *_clinic("14", "Elm Family Doctors", 6_400_000_000, 2),
    ]
    cms.tables[module._SERVICES.uuid] = [
        # Most people work in an office, and 72% of the visits are in a hospital.
        *(seen(f"610000000{n}", "99213", 140) for n in range(2)),
        seen("6100000002", "99232", 720),
        # Most visits are in one busy office, and most people work in a hospital.
        seen("6200000000", "99213", 700),
        *(seen(f"620000000{n}", "99232", 150) for n in (1, 2)),
        # No place has half of the visits.
        *(seen("6300000000", code, 40) for code in ("99213", "99232", "99309")),
        *(seen(f"640000000{n}", "99213", 70) for n in range(2)),
        seen("6400000001", "99232", 60),
    ]
    marked = await ask(PRACTICES, state="VT", specialty="primary care")
    found = {row["name"]: row["main_setting"] for row in marked.data["practices"]}
    assert found == {
        "Two Desks And A Ward": "hospital",
        "Night Rounds": "mixed",
        "Half And Half": "mixed",
        "Elm Family Doctors": "office",
    }
    office = await ask(PRACTICES, state="VT", specialty="primary care", setting="office")
    assert [r["name"] for r in office.data["practices"]] == ["Elm Family Doctors"]
    strict = await ask(
        PRACTICES, state="VT", specialty="primary care", setting="office", min_setting_share=0.8
    )
    assert strict.data["practices"] == []


async def test_primary_care_leaves_out_clinics_of_other_doctors(ask, cms) -> None:
    def clinic(pac: str, name: str, start: int, jobs: list[str]):
        size = {"Group Reassignments and Physician Assistants": str(len(jobs))}
        return [
            member(pac, f"O{pac}", name, "VT", str(start + n), job) | size
            for n, job in enumerate(jobs)
        ]

    cms.tables[module._GROUPS.uuid] = [
        *clinic("11", "Elm Family", 6_100_000_000, ["Family Practice"] * 3 + ["Podiatry"]),
        # More podiatrists than family doctors.
        *clinic("12", "Vein Room", 6_200_000_000, ["Family Practice"] * 2 + ["Podiatry"] * 3),
        # Three kinds of heart doctor, none as many as the family doctors.
        *clinic(
            "13",
            "Heart Room",
            6_300_000_000,
            ["Family Practice"] * 2
            + ["Cardiology"] * 2
            + ["Interventional Cardiology"] * 2
            + ["Cardiac Electrophysiology"] * 2,
        ),
    ]
    result = await ask(PRACTICES, state="VT", specialty="primary care")
    assert [row["name"] for row in result.data["practices"]] == ["Elm Family"]
    assert result.data["mixed_practices"] == 2
    assert "too few for primary care" in result.data["note"]
    every = await ask(PRACTICES, state="VT", specialty="primary care", main_specialty_only=False)
    assert len(every.data["practices"]) == 3
    # Another specialty is asked as before.
    family = await ask(PRACTICES, state="VT", specialty="family practice")
    assert len(family.data["practices"]) == 3


async def test_visits_that_cannot_be_read_are_named(ask, cms, monkeypatch) -> None:
    cms.change = lambda path, rows: [{}] if path == module._SERVICES.uuid else rows
    result = await ask(PRACTICES, state="OH", specialty="orthopedics")
    assert result.data["practices"][0]["main_setting"] is None
    assert "CMS did not return the visits" in result.data["note"]
    with pytest.raises(UpstreamError):
        await ask(PRACTICES, state="OH", specialty="orthopedics", setting="office")
    monkeypatch.setattr(module, "_MAX_VISIT_PEOPLE", 1)
    with pytest.raises(InvalidOptions, match="Add a city"):
        await ask(PRACTICES, state="OH", specialty="orthopedics", setting="office")


async def test_one_person_finds_the_whole_practice(ask) -> None:
    # This nurse is in one of the two enrollments of the practice.
    result = await ask(PRACTICES, npi="1000000003")
    assert [r["clinicians"] for r in result.data["practices"]] == [5]


async def test_one_doctor_does_not_name_a_therapy_company(ask, cms) -> None:
    job, doctor = "Physical Therapist In Private Practice", "Physical Medicine And Rehabilitation"
    size = {"Group Reassignments and Physician Assistants": "20"}
    people = [member("8", "O8", "Elm Therapy", "VT", f"60000000{n:02}", job) for n in range(19)]
    people.append(member("8", "O8", "Elm Therapy", "VT", "6000000099", doctor))
    cms.tables[module._GROUPS.uuid] = [row | size for row in people]
    row = (await ask(PRACTICES, state="VT")).data["practices"][0]
    assert row["main_specialty"] == "Physical Therapist"
    assert row["main_physician_specialty"] == "Physical Medicine and Rehabilitation"
    asked = await ask(PRACTICES, state="VT", specialty="physical medicine and rehabilitation")
    assert (asked.data["total"], asked.data["mixed_practices"]) == (0, 1)


async def test_doctors_name_a_practice_with_more_nurses(ask, cms) -> None:
    size = {"Group Reassignments and Physician Assistants": "3"}
    jobs = [NURSE, NURSE, HEART]
    cms.tables[module._GROUPS.uuid] = [
        member("8", "O8", "Elm Heart", "VT", f"600000000{n}", job) | size
        for n, job in enumerate(jobs)
    ]
    row = (await ask(PRACTICES, state="VT")).data["practices"][0]
    assert row["main_specialty"] == HEART


async def test_written_in_specialties_count_as_doctors(ask, cms) -> None:
    size = {"Group Reassignments and Physician Assistants": "2"}
    jobs = ["Maternal-Fetal Medicine", "Not Sure"]
    cms.tables[module._GROUPS.uuid] = [
        member("8", "O8", "Elm Mothers", "VT", f"600000000{n}", job) | size
        for n, job in enumerate(jobs)
    ]
    result = await ask(PRACTICES, state="VT", specialty="maternal fetal medicine")
    row = result.data["practices"][0]
    assert (row["clinicians"], row["physicians"], row["in_asked_specialty"]) == (2, 1, 1)
    assert "People with no clear specialty: 1." in result.data["note"]


async def test_practices_in_a_city(ask, cms) -> None:
    here = {"Rndrng_Prvdr_City": "Dayton", "Rndrng_Prvdr_State_Abrvtn": "OH"}
    cms.tables[module._VOLUME.uuid] = [
        billed("1000000000", "Jane", "Smith", ORTHO, 300, **here),
        billed("2000000004", "Kim", "Example", ORTHO, 300, **here),
        billed("2000000005", "Ana", "Example", ORTHO, 300, **here),
        billed("3000000000", "Sam", "Example", ORTHO, 300),
    ]
    for options in (
        {"query": "orthopedic groups in Dayton, Ohio"},
        {"specialty": "orthopedics", "city": "Dayton", "state": "OH"},
        {"specialty": "orthopedics", "city": "Dayton, OH"},
    ):
        result = await ask(PRACTICES, main_specialty_only=False, **options)
        rows = result.data["practices"]
        assert [(r["name"], r["clinicians_in_city"]) for r in rows] == [
            ("State Health", 2),
            (BONES, 1),
        ]
        assert "own address in the yearly billing file" in result.data["note"]
    with pytest.raises(InvalidOptions, match="Add a state"):
        await ask(PRACTICES, query="orthopedic groups in Dayton")


async def test_location_file_over_the_response_limit_is_read(ask, cms) -> None:
    limit = ask.adapter._settings.max_response_bytes
    cms.files["Address"] += "I1,,,\n" * (limit // 6 + 1)
    assert len(cms.files["Address"]) > limit
    result = await ask(PRACTICES, state="OH")
    assert any(row["locations"] for row in result.data["practices"])


async def test_missing_location_file_is_named(ask, cms) -> None:
    cms.files["Address"] = "OTHER\n"
    result = await ask(PRACTICES, state="OH")
    assert result.data["practices"][0]["locations"] is None
    assert "did not return its file of practice locations" in result.data["note"]
    with pytest.raises(UpstreamError, match="min_locations cannot be checked"):
        await ask(PRACTICES, state="OH", min_locations=2)


async def test_practices_by_number_of_places(ask) -> None:
    every = (await ask(PRACTICES, state="OH")).data["practices"]
    most = max(row["location_count"] for row in every)
    found = (await ask(PRACTICES, state="OH", min_locations=most)).data
    assert found["practices"] and found["total"] < len(every)
    assert {row["location_count"] for row in found["practices"]} == {most}
    assert "two offices in one ZIP code are one place" in found["note"]


async def test_practice_filters(ask, cms) -> None:
    async def found(**options: object) -> list[str]:
        return names(await ask(PRACTICES, **options), "practices")

    assert await found(state="OH", specialty=ORTHO, main_specialty_only=False) == [
        BONES,
        "State Health",
        "Solo Bones Llc",
    ]
    assert await found(state="OH", specialty=ORTHO, min_in_specialty=3) == [BONES]
    assert await found(state="OH", min_physicians=4) == ["State Health"]
    assert await found(state="OH", min_clinicians=5) == ["State Health", BONES]
    assert await found(state="OH", max_clinicians=1) == ["Solo Bones Llc"]
    # One read of the state answers all of them. The others count other states.
    whole = [p for p in cms.sent(module._GROUPS.uuid) if "<>" not in p.values()]
    assert len(whole) == 1


@pytest.mark.parametrize(
    ("options", "found"),
    [
        ({"query": "Buckeye Orthopedics"}, [(BONES, "OH"), (BONES, "KY")]),
        ({"query": "buckeye orthopaedic group"}, [(BONES, "OH"), (BONES, "KY")]),
        ({"query": "Buckeye Orthopedics Kentucky"}, [(BONES, "KY")]),
        ({"query": "Buckeye Orthopedics", "state": "OH"}, [(BONES, "OH")]),
        ({"query": "Texas Joint Clinic"}, [("Texas Joint Clinic Pa", "TX")]),
        ({"query": "orthopedic groups in Texas"}, [("Texas Joint Clinic Pa", "TX")]),
        ({"query": "heart doctors in Texas"}, []),
        ({"query": "groups in Texas"}, [("Texas Joint Clinic Pa", "TX")]),
        ({"query": "Buckeye in Texas"}, []),
        ({"npi": "2000000001"}, [("State Health", "OH")]),
        ({"pac_id": "0345000001"}, [(BONES, "OH"), (BONES, "KY")]),
        ({"pac_id": "345000001", "state": "KY"}, [(BONES, "KY")]),
    ],
)
async def test_ways_to_find_a_practice(ask, options: dict[str, str], found: list) -> None:
    result = await ask(PRACTICES, **options)
    assert [(r["name"], r["state"]) for r in result.data["practices"]] == found


async def test_a_tie_counts_as_the_main_specialty(ask, cms) -> None:
    pair = [
        member("7", "O7", "Two Doctors Pc", "VT", "6000000000", ORTHO),
        member("7", "O7", "Two Doctors Pc", "VT", "6000000001", HEART),
    ]
    size = {"Group Reassignments and Physician Assistants": "2"}
    cms.tables[module._GROUPS.uuid] = [*GROUPS, *(row | size for row in pair)]
    for specialty in (ORTHO, "cardiology"):
        result = await ask(PRACTICES, state="VT", specialty=specialty)
        row = result.data["practices"][0]
        assert row["main_specialty"].lower() in specialty.lower()
        assert (row["pac_id"], row["in_asked_specialty"]) == ("0000000007", 1)


async def test_physical_therapy_groups_compare_with_every_specialty(ask, cms) -> None:
    result = await ask(PRACTICES, state="OH", specialty="nurse practitioner")
    # A surgery practice is not a nurse practice, although nurses are not doctors.
    assert result.data["total"] == 0
    assert result.data["mixed_practices"] == 1


async def test_practice_size_must_agree_with_cms(ask, cms) -> None:
    cms.tables[module._GROUPS.uuid] = GROUPS[1:]
    with pytest.raises(UpstreamError, match="O1 has 4 members but returned 3"):
        await ask(PRACTICES, state="OH")


async def test_broad_practice_words_need_a_state(ask, cms, monkeypatch) -> None:
    monkeypatch.setattr(module, "_MAX_NAME_ROWS", 2)
    with pytest.raises(InvalidOptions, match="too many. Add a state"):
        await ask(PRACTICES, query="Buckeye")


async def test_practices_by_record_system(ask, monkeypatch) -> None:
    def system(people: list[int], size: int | None = None) -> PracticeSystem | None:
        named = {1000000000: "Epic", 2000000000: "athenahealth"}.get(min(people))
        return PracticeSystem((named,), 3, 3, 40, 2024) if named else None

    monkeypatch.setattr(module, "practice_system", system)
    every = await ask(PRACTICES, state="OH")
    found = {row["name"]: row["record_system"] for row in every.data["practices"]}
    assert found[BONES]["record_systems"] == ["Epic"]
    assert found[BONES]["year"] == 2024
    assert found["Solo Bones Llc"] is None
    assert "the public file does not show it" in every.data["note"]
    epic = await ask(PRACTICES, state="OH", record_system="epic")
    assert names(epic, "practices") == [BONES]
    assert "Of 3 practices that fit otherwise, 1 have no known record system" in epic.data["note"]
    with pytest.raises(InvalidOptions, match="No record system here"):
        await ask(PRACTICES, state="OH", record_system="Nosuchsystem")


async def test_practice_payments_have_a_low_and_a_high_figure(ask, cms, monkeypatch) -> None:
    # One of the three paid surgeons also bills for another practice.
    other = member("9345000009", "O9", "Other Group", "OH", "1000000001", ORTHO)
    other["Group Reassignments and Physician Assistants"] = "1"
    cms.tables[module._GROUPS.uuid] = [*GROUPS, other]
    result = await ask(PRACTICES, pac_id="345000001", state="OH", include_payments=True)
    assert result.data["practices"][0]["medicare_payments"] == {
        "year": "2024",
        "low_usd": 2469.0,
        "high_usd": 3703.5,
        "clinicians_who_bill_only_here": 2,
        "clinicians_who_also_bill_elsewhere": 1,
        "clinicians_without_a_figure": 2,
    }
    assert "not the revenue of the practice" in result.data["note"]
    monkeypatch.setattr(module, "_MAX_PAID_PEOPLE", 2)
    with pytest.raises(InvalidOptions, match="Set a smaller limit"):
        await ask(PRACTICES, pac_id="345000001", state="OH", include_payments=True)


async def test_a_clinic_without_a_name_says_so(ask, cms) -> None:
    kind = "community_health_center"
    cms.tables[module._OTHERS.uuid] = [facility(kind, "361801", "Not Available")]
    result = await ask(FACILITIES, facility_type=kind, state="OH")
    assert names(result) == ["Name not published (CCN 361801)"]
    assert "one site and not one organization" in result.data["note"]


# practice_clinicians.list


async def test_practice_members(ask) -> None:
    result = await ask(MEMBERS, pac_id="345000001", specialty=ORTHO, limit=2)
    rows = result.data["clinicians"]
    assert [row["npi"] for row in rows] == ["1000000000", "1000000001"]
    assert (result.data["total"], result.page.next_cursor) == (3, "2")
    assert (rows[0]["medicare_patients"], rows[0]["city"]) == (300, "Saint Louis")
    assert "can be a home" in rows[0]["address_label"]
    assert [(p["state"], p["clinicians"]) for p in result.data["practices"]] == [
        ("OH", 5),
        ("KY", 1),
    ]
    last = await ask(MEMBERS, pac_id="0345000001", offset=3, limit=2)
    assert (last.data["total"], last.page.next_cursor) == (5, None)
    # This nurse is not in the yearly file, so nothing is filled in.
    nurse = next(row for row in last.data["clinicians"] if row["npi"] == "1000000003")
    assert nurse["medicare_patients"] is None and "address_label" not in nurse
    assert "last_name" not in nurse
    assert result.primitives[0].affiliations == [BONES, BONES]


async def test_members_are_sorted_by_surname_with_the_year(ask, cms) -> None:
    size = {"Group Reassignments and Physician Assistants": "2"}
    cms.tables[module._GROUPS.uuid] = [
        member("8", "O8", "Elm Heart", "VT", npi, HEART, **{"Individual Last Name": last}) | size
        for npi, last in (("1000000001", "Young"), ("1000000002", "Adams"))
    ]
    result = await ask(MEMBERS, pac_id="8000000000"[:1].zfill(10))
    assert names(result, "clinicians") == ["Pat Adams", "Pat Young"]
    assert "Patients and payments are for 2024" in result.data["note"]


async def test_member_counts_practices_not_enrollments(ask) -> None:
    result = await ask(MEMBERS, pac_id="345000001", limit=1)
    row = result.data["clinicians"][0]
    # Three enrollments in two states are one practice.
    assert (row["npi"], row["practice_count"], len(row["practices"])) == ("1000000000", 1, 2)
    assert (row["enrollment_ids"], row["billing_kinds"]) == (["I0000"], ["Reassignment"])


async def test_unknown_practice_and_empty_specialty(ask) -> None:
    none = await ask(MEMBERS, pac_id="0000000009")
    assert none.data["note"].startswith("CMS has no practice with this pac_id.")
    empty = await ask(MEMBERS, pac_id="0345000001", specialty="dermatology")
    assert empty.data["total"] == 0
    assert empty.data["note"].startswith("The practice has nobody in this specialty")


# nursing_home_chains.search


async def test_chains(ask) -> None:
    result = await ask(CHAINS)
    assert [row["chain"] for row in result.data["chains"]] == [
        "THE OAK GROUP",
        "ELM CARE",
        "NEW CARE",
    ]
    row = result.data["chains"][0]
    assert (row["chain_id"], row["average_overall_5_star_rating"]) == ("10", 3.2)
    assert row["total_amount_of_fines_in_dollars"] == 1200.5
    assert result.data["chains"][2]["average_overall_5_star_rating"] is None
    assert result.data["national_average"]["number_of_facilities"] == 14000
    low = await ask(CHAINS, max_rating=2)
    assert [row["chain"] for row in low.data["chains"]] == ["ELM CARE"]
    high = await ask(CHAINS, min_rating=2, min_facilities=10, query="Oak")
    assert high.data["total"] == 1
    assert (await ask(CHAINS, query="Birch")).data["note"].startswith("No chain fits")


# Specialties and places


@pytest.mark.parametrize(
    ("text", "first"),
    [
        ("orthopaedic surgeons", "Orthopedic Surgery"),
        ("Ortho", "Orthopedic Surgery"),
        ("orthopedic groups", "Orthopedic Surgery"),
        ("OB/GYN", "Obstetrics and Gynecology"),
        ("ob-gyn", "Obstetrics and Gynecology"),
        ("ENT", "Otolaryngology"),
        ("eye doctors", "Ophthalmology"),
        ("dermatologist", "Dermatology"),
        ("physical therapy", "Physical Therapist"),
        ("psychiatrists", "Psychiatry"),
        ("podiatrist", "Podiatry"),
        ("neurosurgeon", "Neurosurgery"),
        ("family doctor", "Family Practice"),
        ("primary care physicians", "Family Practice"),
        ("pediatrician", "Pediatric Medicine"),
        ("physician assistants", "Physician Assistant"),
        ("CRNA", "Nurse Anesthetist"),
        ("radiologist", "Diagnostic Radiology"),
    ],
)
def test_specialty_words(text: str, first: str) -> None:
    assert module._specialties(text)[0].name == first


def test_every_published_specialty_finds_itself() -> None:
    for specialty in module._SPECIALTIES.values():
        for text in (specialty.name, *specialty.published):
            assert specialty in module._specialties(text), text
        for text in specialty.written_in:
            assert module._specialty_name(text.upper()) == specialty.name


@pytest.mark.parametrize("text", ["ophthalmolgy", "doctors", "astrology"])
def test_unknown_specialty_suggests_names(text: str) -> None:
    with pytest.raises(InvalidOptions, match="Use one of") as error:
        module._specialties(text)
    if text == "ophthalmolgy":
        assert "Ophthalmology" in str(error.value)


def test_city_spellings() -> None:
    assert {"FT WORTH", "FORT WORTH", "FT. WORTH"} <= set(module._city_spellings("Ft. Worth"))
    assert {"O'FALLON", "O FALLON", "OFALLON"} <= set(module._city_spellings("OFallon"))
    for asked in ("Winston-Salem", "Winston Salem"):
        assert {"WINSTON SALEM", "WINSTON-SALEM"} <= set(module._city_spellings(asked))
    alene = {"COEUR D'ALENE", "COEUR D ALENE", "COEUR DALENE", "COEUR D' ALENE"}
    for asked in ("Coeur d'Alene", "Coeur d\u2019Alene", "Coeur D Alene"):
        assert alene <= set(module._city_spellings(asked))
    assert {"SAINT PAUL", "ST. PAUL", "ST PAUL"} <= set(module._city_spellings("St.Paul"))
    assert {"LEE'S SUMMIT", "LEES SUMMIT"} <= set(module._city_spellings("Lees Summit"))
    assert "PORT ST LUCIE" in module._city_spellings("Port Saint Lucie")
    assert "NORTH CHARLESTON" in module._city_spellings("N. Charleston")
    for asked in ("New York City", "NYC", "New York"):
        assert {"NEW YORK", "NEW YORK CITY", "NYC"} <= set(module._city_spellings(asked))
    # A web address has room for about 8,000 letters.
    assert len("".join(module._city_spellings("N. St. Mt. Ft. Ste. d'Elms Hts", "OH"))) < 5_000


@pytest.mark.parametrize(
    ("published", "kind", "group"),
    [
        ("NON-PROFIT - CHURCH", "hospice", "nonprofit"),
        ("NOT FOR PROFIT", "dialysis", "nonprofit"),
        ("Private (Non-Profit)", "intellectual_disability_facility", "nonprofit"),
        ("FOR PROFIT", "dialysis", "for_profit"),
        ("Private, for profit", "hospital", "for_profit"),
        ("LIMITED LIABILITY CORPORATION", "nursing_home", "for_profit"),
        ("CORPORATION", "nursing_home", "for_profit"),
        ("CORPORATION", "portable_xray", None),
        ("HOSPITAL DISTRICT", "nursing_home", "government"),
        ("GOVERNMENT - STATE/COUNTY", "community_health_center", "government"),
        ("COMBINATION GOVERNMENT AND NONPROFIT", "hospice", None),
        ("OTHER", "community_health_center", None),
        (None, "hospital", None),
    ],
)
def test_owner_kinds(published: str | None, kind: str, group: str | None) -> None:
    assert module._owner_kind(published, kind) == group


# Wrong options


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (FACILITIES, {}),
        (FACILITIES, {"facility_type": "hotel"}),
        (FACILITIES, {"facility_type": "hospital", "chain": "HCA"}),
        (FACILITIES, {"facility_type": "hospice", "min_beds": 5}),
        (FACILITIES, {"facility_type": "hospice", "hospital_type": "short_term"}),
        (FACILITIES, {"facility_type": "hospital", "min_beds": 50, "max_beds": 5}),
        (FACILITIES, {"facility_type": "hospital", "state": "Ontario"}),
        (FACILITIES, {"facility_type": "hospital", "min_rating": 4}),
        (CLINICIANS, {}),
        (CLINICIANS, {"npi": "123"}),
        (CLINICIANS, {"state": "OH", "limit": 101}),
        (PRACTICES, {"specialty": "cardiology"}),
        (PRACTICES, {"state": "OH", "min_in_specialty": 5}),
        (PRACTICES, {"state": "OH", "min_clinicians": 5, "max_clinicians": 2}),
        (MEMBERS, {"pac_id": "abc"}),
        (CHAINS, {"min_rating": 4, "max_rating": 2}),
    ],
)
async def test_wrong_options(ask, capability: str, options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await ask(capability, **options)


# Failures of the service

CASES = [
    (FACILITIES, {"facility_type": "hospital"}, "_HOSPITALS"),
    (CLINICIANS, {"state": "MO"}, "_VOLUME"),
    (CLINICIANS, {"name": "Smith"}, "_VOLUME"),
    (PRACTICES, {"state": "OH"}, "_GROUPS"),
    (MEMBERS, {"pac_id": "0345000001"}, "_GROUPS"),
    (CHAINS, {}, "_CHAINS"),
]


@pytest.mark.parametrize(("capability", "options", "table"), CASES)
async def test_missing_column_is_named(ask, cms, capability, options, table) -> None:
    column = {
        "_HOSPITALS": "BED_CNT",
        "_VOLUME": "Rndrng_Prvdr_Ent_Cd",
        "_GROUPS": "Group State Code",
        "_CHAINS": "Chain ID",
    }[table]
    cms.change = lambda uuid, rows: [{k: v for k, v in r.items() if k != column} for r in rows]
    with pytest.raises(UpstreamError, match=f"Missing: .*{column}"):
        await ask(capability, **options)


@pytest.mark.parametrize(("capability", "options", "table"), CASES)
async def test_short_reply_is_an_error(ask, cms, capability, options, table) -> None:
    uuid = getattr(module, table).uuid
    cms.change = lambda path, rows: rows[:-1] if path == uuid else rows
    with pytest.raises(UpstreamError, match="Try again"):
        await ask(capability, **options)


@pytest.mark.parametrize(("capability", "options", "table"), CASES[:5])
async def test_ignored_filter_is_an_error(ask, cms, capability, options, table) -> None:
    cms.ignore.add("filter")
    with pytest.raises(UpstreamError, match="do not fit the filter"):
        await ask(capability, **options)


async def test_ignored_filter_is_seen_in_the_count(ask, cms, monkeypatch) -> None:
    async def same(*_: object) -> Any:
        return httpx.Response(200, json={"found_rows": 9, "total_rows": 9})

    monkeypatch.setattr(ask.adapter, "_get", same)
    with pytest.raises(UpstreamError, match="ignored the filter"):
        await ask.adapter._count(module._GROUPS, {"filter[Nope]": "x"})


async def test_ignored_sort_is_an_error(ask, cms) -> None:
    cms.ignore.add("sort")
    with pytest.raises(UpstreamError, match="ignored the sort"):
        await ask(CLINICIANS, state="MO")


@pytest.mark.parametrize(("capability", "options", "table"), CASES)
async def test_upstream_error(settings, capability, options, table) -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(500, text="down"))
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    adapter = module.build_adapters(settings, http)[0]
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, capability, options)
    await http.close()


async def test_missing_period_is_said(ask, cms, monkeypatch) -> None:
    monkeypatch.setitem(NAMES, module._CHAINS.uuid, "Data Dictionary")
    result = await ask(CHAINS)
    assert result.data["period"] is None
    assert "did not give the period" in result.data["note"]


def test_descriptor(ask) -> None:
    descriptor = ask.adapter.descriptor
    assert ask.adapter.primitive_capabilities() == {c.id for c in descriptor.capabilities}
    assert "government-works" in descriptor.license
    cases = json.loads(open("scripts/cases/cms_quality.json").read())
    assert sorted(case["capability"] for case in cases) == sorted(
        c.id for c in descriptor.capabilities
    )
