from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import epa_facilities
from pergamon.providers.epa_facilities import build_adapters

SEARCH = "facilities.search"
GET = "facilities.get"
CONTACTS = "contacts.search"
WATER = "water_systems.search"
YEAR = datetime.now(UTC).year - 1
REPORT = f"13{YEAR % 100:02}"

INDUSTRIES = {
    "22": "Utilities",
    "221112": "Fossil Fuel Electric Power Generation",
    "22132": "Sewage Treatment Facilities",
    "31-33": "Manufacturing",
    "311": "Food Manufacturing",
    "31212": "Breweries",
    "325": "Chemical Manufacturing",
    "325211": "Plastics Material and Resin Manufacturing",
    "32552": "Adhesive Manufacturing",
    "326": "Plastics and Rubber Products Manufacturing",
    "4246": "Chemical and Allied Products Merchant Wholesalers",
    "42461": "Plastics Materials and Basic Forms Merchant Wholesalers",
    "7225": "Restaurants and Other Eating Places",
    "9999": "Toy Stores (except Adhesive)",
}


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


def _site(name: str, city: str = "SPRINGFIELD", county: str = "CLARK", **more: Any) -> Any:
    row = dict.fromkeys(epa_facilities._ECHO_NAMES)
    number = str(110000000000 + sum(map(ord, name + city)))
    return {
        **row,
        "RegistryID": number,
        "FacName": name,
        "FacCity": city,
        "FacState": "OH",
        "FacCounty": county,
        **more,
    }


ACME = _site(
    "ACME COATINGS",
    FacStdCountyName="CLARK COUNTY",
    FacActiveFlag="Y",
    FacMajorFlag=None,
    CurrVioFlag="1",
    CurrSvFlag="0",
    FacLat="39.9",
    FacDateLastPenalty="09/23/2026",
    FacTotalPenalties="$1,495,000",
    FacLastPenaltyAmt="#",
    FacInspectionCount="4",
    TRIReleasesTransfers="1,351,515",
    FacNAICSDescs="325510: Paint, Coating and Adhesive Making, 484110: General Freight, Local",
    AIRIDs="OH01 OH02",
    AIRNames="ACME COATINGS, ACME, INC., ACME PLANT 2",
    RCRANames="ACME PLANT 2",
)


def _csv(rows: list[dict[str, Any]], columns: set[str]) -> str:
    out = io.StringIO()
    names = sorted(columns)
    writer = csv.DictWriter(out, names, restval="")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue() if rows else ""


def _plant(tri_id: str, name: str, **more: Any) -> dict[str, Any]:
    return {
        "tri_facility_id": tri_id,
        "reporting_year": str(YEAR),
        "facility_name": name,
        "city_name": "SPRINGFIELD",
        "county_name": "CLARK",
        "state_abbr": "OH",
        "zip_code": "45501",
        "parent_co_name": "NA",
        "asgn_public_contact": "PAT EXAMPLE",
        "asgn_public_phone": "5555550100",
        "asgn_public_contact_email": "Pat@Example.org",
        **more,
    }


def _form(tri_id: str, year: int = YEAR, **more: Any) -> dict[str, Any]:
    return {
        "tri_facility_id": tri_id,
        "reporting_year": str(year),
        "certif_name": "SAM SAMPLE",
        "certif_official_title": "PLANT MANAGER",
        "certif_date_signed": f"{YEAR + 1}-06-20",
        "cas_chem_name": "Toluene",
        **more,
    }


def _system(pwsid: str, name: str, people: int, **more: Any) -> dict[str, Any]:
    return {
        "pwsid": pwsid,
        "pws_name": name,
        "population_served_count": str(people),
        "service_connections_count": "50",
        "pws_type_code": "CWS",
        "owner_type_code": "L",
        "primary_source_code": "GW",
        "is_wholesaler_ind": "N",
        "primacy_agency_code": "OH",
        "admin_name": "EXAMPLE, ALEX",
        "org_name": "TOWN OF EXAMPLE",
        "email_addr": "Alex@Example.org",
        "phone_number": "555-555-0101",
        "address_line1": "1 MAIN ST",
        "city_name": "DAYTON",
        "state_code": "OH",
        **more,
    }


DFR: dict[str, Any] = {
    "RegistryID": "110000000001",
    "Permits": [
        {
            "Statute": "",
            "EPASystem": "FRS",
            "SourceID": "110000000001",
            "FacilityName": "ACME COATINGS",
            "FacilityCity": "SPRINGFIELD",
            "FacilityState": "OH",
            "Latitude": "39.9",
        },
        {
            "Statute": "EP313",
            "EPASystem": "TRI",
            "SourceID": "45501CMCTN1",
            "FacilityName": "ACME PLANT",
        },
        {
            "Statute": "SDWA",
            "EPASystem": "SDWIS",
            "SourceID": "OH0000001",
            "FacilityName": "ACME WELL",
            "ExpDate": "07/31/2027",
        },
    ],
    "EnforcementComplianceSummaries": {
        "Summaries": [{"Statute": "CAA", "QtrsInNC": "10", "TotalPenalties": "$5,000"}]
    },
    "NAICS": {
        "Sources": [{"NAICSCodes": [{"NAICSCode": "325510", "NAICSDesc": "Paint Making"}] * 2}]
    },
    "ComplianceHistory": {
        "Inspection": [
            {"Statute": "CAA", "Date": "01/05/2025", "InspectionType": "Older"},
            {"Statute": "RCRA", "Date": "02/01/2026", "InspectionType": "Newer"},
            {"Statute": "CAA", "Date": "03/01/2024", "InspectionType": "Oldest"},
        ]
    },
    "Notices": {},
    "FormalActions": {
        "Action": [{"Statute": "CAA", "ActionDate": "07/13/2026", "PenaltyAmount": "$960,000"}]
    },
    "ICISFormalActions": None,
    "AirCompliance": {
        "Sources": [
            {
                "HPVProgramsPollutants": [
                    {
                        "SourceID": "OH01",
                        "ERPType": "HPV",
                        "AirPrograms": "CAASIP",
                        "AirPollutants": "Sulfur dioxide",
                        "Agency": "OH",
                        "Qtr10Status": "06/23/2026",
                        "Qtr11Status": "--->",
                        "Qtr12Status": "--->",
                    }
                ],
                "FRVProgramsPollutants": [
                    {"ERPType": "FRV", "AirPollutants": "Soot", "Qtr2Status": "04/30/2024"}
                ],
            }
        ]
    },
    "RCRACompliance": {
        "Sources": [
            {
                "Violations": [
                    {
                        "ViolationType": "262.A",
                        "Violation": "Generators - General",
                        "Qtr6Status": "05/12/2025-06/27/2025",
                    }
                ]
            }
        ]
    },
    "ViolationsEnforcementActions": {
        "Sources": [
            {
                "Violations": [
                    {"ViolationID": None, "ContaminantName": None},
                    {
                        "ViolationID": "7",
                        "ContaminantName": "Lead",
                        "NonCompliancePeriodBeginDate": "04/01/2025",
                        "ResolvedDate": "06/30/2025",
                    },
                ]
            }
        ]
    },
    "CWAEffluentComplianceEXP": {
        "Header": {"Qtr1Start": "10/01/2023", "Qtr2Start": "01/01/2024"},
        "Sources": [
            {
                "Parameters": [
                    {
                        "ParameterName": "Zinc",
                        "DischargePoint": "001",
                        "MeasurementType": "Average",
                        "SourceID": "OH03",
                        "Qtr1Value": "485%",
                        "Qtr2Value": None,
                    },
                    {"ParameterName": "Iron", "Qtr1Value": None},
                ]
            }
        ],
    },
    "TRIHistory": {
        "Sources": [
            {
                "ReleaseYear": [
                    {"Year": "2023", "TotalReleasesTransfers": "20"},
                    {"Year": "2024", "TotalReleasesTransfers": "4,305,113"},
                ]
            }
        ]
    },
    "TRIReleases": {
        "Header": [{"Year2": "2024", "Year1": "2023"}],
        "Chemicals": [
            {"ChemicalName": "Lead", "Year2Pounds": "5", "Year1Pounds": "900"},
            {"ChemicalName": "Toluene", "Year2Pounds": "700", "Year1Pounds": "1"},
            {"ChemicalName": "Never", "Year2Pounds": "0", "Year1Pounds": None},
        ],
    },
    "DmrPollLoads": {
        "Header": [{"Year2": "2025", "Year1": "2024"}],
        "Loads": [
            {
                "SourceID": "OH03",
                "LoadingsType": "Loads (lb/year)",
                "Year2Value": "30",
                "Year1Value": "1,200",
            },
            {"SourceID": "OH04", "LoadingsType": "Loads (lb/year)", "Year2Value": "7"},
        ],
    },
    "RCRAWasteHistory": {
        "Header": [{"Year1": "2025"}],
        "WasteHistory": [{"SourceID": "OHD01", "WasteType": "Waste", "Year1Value": "9"}],
    },
    "SystemExtractDates": {
        "Dates": [{"EPASystem": "TRI", "SystemExtractDate": "12/01/2026"}],
    },
}


class Epa:
    """Both services with made-up records. ``asked`` keeps each request."""

    def __init__(self) -> None:
        self.sites: list[dict[str, Any]] = [ACME]
        self.together = True
        self.listed: int | None = None
        self.paged: int | None = None
        self.error: str | None = None
        self.dfr = DFR
        self.count = 21_000
        self.plants = [_plant("45501CMCTN1", "ACME COATINGS")]
        self.older: list[dict[str, Any]] = []
        self.forms = [_form("45501CMCTN1")]
        self.codes = [{"tri_facility_id": "45501CMCTN1", "naics_code": "325510"}]
        self.systems = [_system("OH0000001", "EXAMPLE VILLAGE", 900)]
        self.areas = [{"pwsid": "OH0000001", "county_served": "Clark", "city_served": ""}]
        self.broken: set[str] = set()
        self.dropped: set[str] = set()
        self.asked: list[httpx.URL] = []

    def params(self, service: str) -> list[dict[str, str]]:
        return [dict(url.params) for url in self.asked if url.path.endswith(service)]

    def paths(self) -> list[str]:
        return [url.path for url in self.asked if url.host == "data.epa.gov"]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request.url)
        if request.url.host == "data.epa.gov":
            return self._facts(request.url.path)
        return httpx.Response(200, json={"Results": self._echo(request.url)})

    def _echo(self, url: httpx.URL) -> dict[str, Any]:
        service = url.path.split(".")[-1]
        if service == "naics_codes":
            rows = [{"ValueCode": k, "ValueDescription": v} for k, v in INDUSTRIES.items()]
            filler = [{"ValueCode": str(n), "ValueDescription": "Other"} for n in range(800, 900)]
            return {"LuValues": rows + filler}
        if self.error:
            return {"Error": {"ErrorMessage": self.error}}
        if service == "get_dfr":
            return self.dfr
        listed = len(self.sites) if self.listed is None else self.listed
        if not self.together and "p_fntype" in url.params:
            listed = 0
        if service == "get_facilities":
            self.size = int(url.params["responseset"])
            return {
                "QueryID": "181",
                "QueryRows": str(listed),
                "CVRows": "8",
                "SVRows": "5",
                "FEARows": "3",
            }
        start = (int(url.params["pageno"]) - 1) * self.size
        rows = [
            {k: v for k, v in row.items() if k not in self.dropped}
            for row in self.sites[start : start + self.size]
        ]
        return {
            "QueryRows": str(listed if self.paged is None else self.paged),
            "Facilities": rows,
        }

    def _facts(self, path: str) -> httpx.Response:
        parts = path.removeprefix("/efservice/").split("/")
        table = parts[0].split(".")[-1]
        if table in self.broken:
            return httpx.Response(400)
        if "COUNT" in parts:
            return httpx.Response(200, json=[{"TOTALQUERYRESULTS": self.count}])
        rows = {
            "tri_facility_history": self.plants + self.older,
            "tri_reporting_form": self.forms,
            "tri_submission_naics": self.codes,
            "water_system": self.systems,
            "geographic_area": self.areas,
        }[table]
        if "reporting_year" in parts:
            year = next(part for part in parts if part.isdigit() and len(part) == 4)
            rows = [row for row in rows if row["reporting_year"] == year]
        if "in" in parts:
            ids = parts[parts.index("in") + 1].split(",")
            rows = [r for r in rows if (r.get("tri_facility_id") or r.get("pwsid")) in ids]
        columns = epa_facilities._NEEDED[table] - self.dropped
        kept = [{k: v for k, v in row.items() if k in columns} for row in rows]
        return httpx.Response(200, text=_csv(kept, columns))


@pytest.fixture
def epa() -> Epa:
    return Epa()


async def _call(epa: Epa, capability: str, **options: Any) -> Any:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(epa), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


def _names(result: Any, key: str = "facilities") -> list[str]:
    return [row["name"] for row in result.data[key]]


async def test_search_reads_every_field_of_a_site(epa: Epa) -> None:
    result = await _call(epa, SEARCH, state="Ohio", violation="current")
    site = result.data["facilities"][0]
    assert site["name"] == "ACME COATINGS"
    assert site["county"] == "CLARK COUNTY"
    assert site["latitude"] == 39.9
    assert site["penalties_5_years_usd"] == 1_495_000
    assert site["last_penalty_usd"] is None
    assert site["last_penalty_date"] == "2026-09-23"
    assert site["inspections_5_years"] == 4
    assert site["toxic_releases_lb"] == 1_351_515
    assert (site["has_active_permit"], site["is_major"]) == (True, None)
    assert (site["in_violation_now"], site["in_serious_violation_now"]) == (True, False)
    assert site["industries"] == [
        {"code": "325510", "name": "Paint, Coating and Adhesive Making"},
        {"code": "484110", "name": "General Freight, Local"},
    ]
    assert site["other_names"] == ["ACME, INC.", "ACME PLANT 2"]
    assert site["permit_ids"] == {"air": ["OH01", "OH02"]}
    assert site["report_url"].endswith(f"fid={site['registry_id']}")
    assert result.data["counts"]["in_violation_now"] == 8
    assert result.data["counts"]["in_serious_violation_now"] == 5
    assert result.data["counts"]["with_enforcement_action_5_years"] == 3
    first = result.primitives[0]
    assert (first.location, first.industry) == (
        "SPRINGFIELD, OH",
        "Paint, Coating and Adhesive Making",
    )
    assert "$1,495,000" in first.summary


@pytest.mark.parametrize(
    ("options", "sent", "sort"),
    [
        ({"state": "oh"}, {"p_st": "OH", "p_act": "Y"}, "latest_inspection"),
        ({"state": "Puerto Rico"}, {"p_st": "PR"}, "latest_inspection"),
        ({"violation": "current"}, {"p_cs": "2"}, "latest_inspection"),
        ({"violation": "serious"}, {"p_cs": "3"}, "latest_inspection"),
        ({"violation": "repeated"}, {"p_qiv": "GT2"}, "latest_inspection"),
        (
            {"event": "inspection", "within_years": 2},
            {"p_ysl": "W", "p_ysly": "2"},
            "latest_inspection",
        ),
        ({"event": "violation_notice"}, {"p_iea": "W", "p_ieay": "1"}, "latest_violation_notice"),
        (
            {"event": "enforcement_action", "within_years": 5},
            {"p_fea": "W", "p_feay": "5"},
            "latest_enforcement_action",
        ),
        ({"penalized": True}, {"p_pen": "ANY"}, "latest_penalty"),
        ({"program": "air"}, {"p_med": "A"}, None),
        ({"program": "water"}, {"p_med": "W"}, None),
        ({"program": "hazardous_waste"}, {"p_med": "R"}, None),
        ({"program": "drinking_water", "zip": "45501"}, {"p_med": "S", "p_zip": "45501"}, None),
        ({"program": "toxic_releases"}, {"p_med": "T"}, None),
        ({"major_only": True}, {"p_maj": "Y"}, "latest_inspection"),
        ({"industry": "325"}, {"p_ncs": "325"}, "latest_inspection"),
        ({"state": "OH", "sort": "largest_penalties"}, {}, "largest_penalties"),
    ],
)
async def test_search_sends_filters_that_echo_knows(
    epa: Epa, options: dict[str, Any], sent: dict[str, str], sort: str | None
) -> None:
    result = await _call(epa, SEARCH, **options)
    asked = epa.params("get_facilities")[0]
    assert sent.items() <= asked.items()
    if sort:
        assert result.data["sort"] == sort
        page = epa.params("get_qid")[0]
        assert page["newsort"] == str(epa_facilities._SORTS[sort])
        assert page["descending"] == "Y"


@pytest.mark.parametrize(
    ("sort", "number"),
    [
        ("name", "1"),
        ("latest_penalty", "64"),
        ("largest_penalties", "62"),
        ("latest_enforcement_action", "57"),
        ("latest_violation_notice", "76"),
        ("latest_inspection", "45"),
        ("most_quarters_in_violation", "37"),
        ("largest_toxic_releases", "70"),
        ("largest_greenhouse_gas", "69"),
    ],
)
async def test_each_sort_uses_its_echo_column(epa: Epa, sort: str, number: str) -> None:
    await _call(epa, SEARCH, state="OH", sort=sort)
    assert epa.params("get_qid")[0]["newsort"] == number


async def test_search_by_name_order_and_closed_sites(epa: Epa) -> None:
    result = await _call(epa, SEARCH, state="OH", sort="name", include_inactive=True)
    assert "descending" not in epa.params("get_qid")[0]
    assert "p_act" not in epa.params("get_facilities")[0]
    assert not any("include_inactive" in note for note in result.data["notes"])


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        ("Acme Coatings, Inc.", {"acme coatings", "acmecoatings"}),
        ("Du Pont", {"du pont", "dupont"}),
        ("DuPont", {"du pont", "dupont"}),
        ("A.C.M.E. Paint", {"acme paint", "a c m e paint"}),
        ("AcmePaint", {"acmepaint", "acme paint"}),
        ("Acmé & Sons", {"acme sons", "acme an_ sons"}),
        ("The Acme and Sons Company", {"acme sons", "acme an_ sons"}),
        ("3M", {"3m", "3 m"}),
        ("US Steel", {"us steel", "u s steel"}),
        ("Lowe's", {"lowes", "lowe s"}),
        ("Lowes", {"lowes", "lowe s"}),
        ("Costco", {"costco"}),
        ("Acme Food", {"acme food", "acme foods"}),
        ("Acme Foods", {"acme food", "acme foods"}),
        ("Walgreen", {"walgreen", "walgreens"}),
        ("TT Acme", {"t_ acme", "ttacme"}),
        ("Near or Far", {"nea_ o_ far"}),
    ],
)
def test_names_go_out_in_every_likely_spelling(typed: str, sent: set[str]) -> None:
    forms = epa_facilities._echo_name(typed).split(",")
    assert sent <= set(forms)
    assert len(forms) <= 20


@pytest.mark.parametrize("typed", ["Costco", "Sysco", "Petco", "Texaco", "Masco", "Andover"])
def test_no_spelling_has_a_word_that_echo_skips(typed: str) -> None:
    words = {word for form in epa_facilities._echo_name(typed).split(",") for word in form.split()}
    assert not words & {"co", "corp", "inc", "and", "or"}


@pytest.mark.parametrize(
    ("typed", "sent"), [("Ball Corp", "ball"), ("QZ", "qz,q z"), ("A.", "a co")]
)
def test_short_names_go_out_whole(typed: str, sent: str) -> None:
    assert epa_facilities._echo_name(typed) == sent


def test_two_letters_with_an_and_are_not_joined() -> None:
    assert "pg" not in epa_facilities._echo_name("P&G").split(",")
    assert epa_facilities._same_name("P&G", "P & G PAPER")
    assert not epa_facilities._same_name("P&G", "PG&E STATION")
    assert not epa_facilities._same_name("P&G", "DOUBLE G PAINT SHOP P")


async def test_names_are_searched_as_whole_words(epa: Epa) -> None:
    result = await _call(epa, SEARCH, name="Acme Plant 2")
    assert epa.params("get_facilities")[0]["p_fntype"] == "CONTAINS"
    assert result.data["facilities"][0]["matched_name"] == "ACME PLANT 2"
    assert result.data["facilities"][0]["name_is_current"] is False
    assert result.data["total"] == 1
    assert any("part of any name" in note for note in result.data["notes"])


async def test_a_name_with_its_words_apart_is_searched_again(epa: Epa) -> None:
    epa.together = False
    result = await _call(epa, SEARCH, name="Acme 2")
    assert _names(result) == ["ACME COATINGS"]
    assert epa.params("get_facilities")[1]["p_fn"] == "acme 2"
    assert any("side by side" in note for note in result.data["notes"])


async def test_a_word_in_thousands_of_names_asks_for_more(epa: Epa) -> None:
    epa.listed = 15_853
    with pytest.raises(InvalidOptions, match="15,853 sites with North"):
        await _call(epa, SEARCH, name="North")
    assert epa.params("get_qid") == []


async def test_a_slow_search_stops_and_goes_on_later(
    epa: Epa, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(epa_facilities, "_MAX_SECONDS", -1.0)
    epa.sites = [_site(f"SITE {n}", "NEWARK") for n in range(120)]
    result = await _call(epa, SEARCH, city="New")
    assert len(epa.params("get_qid")) == 1
    assert (result.page.next_cursor, result.data["total"]) == ("50", None)


def _day_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).strftime("%m/%d/%Y")


async def test_only_recent_penalties_when_years_are_given(epa: Epa) -> None:
    days = {"NEW": 20, "LATE": 360, "OLD": 372, "OLDER": 900}
    epa.sites = [_site(name, FacDateLastPenalty=_day_ago(n)) for name, n in days.items()]
    result = await _call(epa, SEARCH, state="OH", penalized=True, within_years=1)
    assert _names(result) == ["NEW", "LATE"]
    assert (result.data["total"], result.page.next_cursor) == (2, None)
    assert "counts" not in result.data
    result = await _call(epa, SEARCH, state="OH", penalized=True, within_years=2)
    assert _names(result) == ["NEW", "LATE", "OLD"]
    result = await _call(epa, SEARCH, state="OH", penalized=True)
    assert result.data["total"] == 4
    first = await _call(epa, SEARCH, state="OH", penalized=True, within_years=1, limit=1)
    assert (first.page.next_cursor, first.data["total"]) == ("1", 2)
    second = await _call(epa, SEARCH, state="OH", penalized=True, within_years=1, limit=1, offset=1)
    assert (_names(second), second.page.next_cursor) == (["LATE"], None)


async def test_reading_stops_at_the_first_old_penalty(epa: Epa) -> None:
    dates = [_day_ago(9)] * 3 + [_day_ago(900)] * 400
    epa.sites = [_site(f"SITE {n}", FacDateLastPenalty=day) for n, day in enumerate(dates)]
    result = await _call(epa, SEARCH, state="OH", penalized=True, within_years=1)
    assert (len(_names(result)), result.data["total"], result.page.next_cursor) == (3, 3, None)
    assert len(epa.params("get_qid")) == 1


async def test_recent_penalties_in_another_order(epa: Epa) -> None:
    epa.sites = [
        _site("OLD", FacDateLastPenalty=_day_ago(900)),
        _site("NEW", FacDateLastPenalty=_day_ago(20)),
        _site("NEVER"),
    ]
    result = await _call(
        epa, SEARCH, state="OH", penalized=True, within_years=1, sort="largest_penalties"
    )
    assert (_names(result), result.data["total"]) == (["NEW"], 1)


@pytest.mark.parametrize(
    ("options", "state", "city", "county"),
    [
        ({"city": "Houston, TX"}, "TX", "Houston", None),
        ({"city": "Houston , Texas", "state": "TX"}, "TX", "Houston", None),
        ({"city": "Houston TX"}, "TX", "Houston", None),
        ({"city": "Washington, D.C."}, "DC", "Washington", None),
        ({"city": "Rocky Mt", "state": "NC"}, "NC", "Rocky Mt", None),
        ({"county": "Los Angeles County, CA"}, "CA", None, "Los Angeles County"),
        ({"county": "Harris Co", "state": "TX"}, "TX", None, "Harris Co"),
    ],
)
def test_a_place_can_name_its_state(
    options: dict[str, str], state: str, city: str | None, county: str | None
) -> None:
    for model in (
        epa_facilities.FacilitySearch,
        epa_facilities.ContactSearch,
        epa_facilities.WaterSystemSearch,
    ):
        read = model.model_validate(options)
        assert (read.state, read.city, read.county) == (state, city, county)


async def test_a_command_word_is_checked_in_the_rows(epa: Epa) -> None:
    epa.sites = [_site("ACME ELECTRONICS"), _site("TT ELECTRONICS", RCRANames="TT")]
    result = await _call(epa, SEARCH, name="TT Electronics")
    assert _names(result) == ["TT ELECTRONICS"]
    assert result.data["total"] == 1


async def test_a_name_that_echo_ignored_is_not_answered_with_other_sites(epa: Epa) -> None:
    epa.sites = [_site(f"SITE {n}") for n in range(12)]
    with pytest.raises(InvalidOptions, match="cannot search for the name"):
        await _call(epa, SEARCH, name="Zebra Works", state="OH")


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("Saint Louis", ["ST. LOUIS", "ST LOUIS", "SAINT LOUIS"]),
        ("St. Louis", ["ST. LOUIS", "ST LOUIS", "SAINT LOUIS"]),
        ("Ofallon", ["O'FALLON"]),
        ("New", []),
    ],
)
async def test_a_city_matches_however_it_is_spelled(epa: Epa, typed: str, found: list[str]) -> None:
    cities = ("ST. LOUIS", "ST LOUIS", "SAINT LOUIS", "ST LOUIS PARK", "O'FALLON", "NEWARK")
    epa.sites = [_site("ACME", city) for city in cities]
    result = await _call(epa, SEARCH, city=typed)
    assert [row["city"] for row in result.data["facilities"]] == found
    assert result.data["total"] == len(found)
    assert "counts" not in result.data


async def test_a_county_is_not_the_city_or_a_longer_name(epa: Epa) -> None:
    epa.sites = [
        _site("ONE", county="HARRIS"),
        _site("TWO", county="", FacStdCountyName="HARRIS COUNTY"),
        _site("THREE", county="HARRISON"),
        _site("FOUR", county="HARRIS CITY"),
    ]
    result = await _call(epa, SEARCH, county="Harris County", state="TX")
    assert _names(result) == ["ONE", "TWO"]
    assert epa.params("get_facilities")[0]["p_co"] == "h%a%r%r%i%s"


async def test_pages_follow_each_other_without_gaps(epa: Epa) -> None:
    epa.sites = [_site(f"SITE {n}") for n in range(7)]
    seen: list[str] = []
    cursor: str | None = "0"
    while cursor is not None:
        result = await _call(epa, SEARCH, state="OH", limit=3, offset=int(cursor))
        assert result.page.total == 7
        seen += _names(result)
        cursor = result.page.next_cursor
    assert seen == [f"SITE {n}" for n in range(7)]


async def test_an_offset_inside_a_block_is_kept(epa: Epa) -> None:
    epa.sites = [_site(f"SITE {n}") for n in range(7)]
    result = await _call(epa, SEARCH, state="OH", limit=3, offset=2)
    assert _names(result) == ["SITE 2", "SITE 3", "SITE 4"]
    assert result.page.next_cursor == "5"


async def test_a_place_search_stops_and_goes_on_later(epa: Epa) -> None:
    epa.sites = [_site(f"SITE {n}", "NEWARK") for n in range(320)] + [_site("LAST", "NEW")]
    result = await _call(epa, SEARCH, city="New")
    assert result.data["facilities"] == []
    assert result.data["total"] is None
    assert result.page.next_cursor == "300"
    assert "Rows up to 300 were checked" in " ".join(result.data["notes"])
    assert "next_cursor" in result.data["notes"][-1]
    assert len(epa.params("get_qid")) == 6
    result = await _call(epa, SEARCH, city="New", offset=300)
    assert _names(result) == ["LAST"]
    assert result.page.next_cursor is None


async def test_place_pages_have_no_gaps(epa: Epa) -> None:
    epa.sites = [_site(f"SITE {n}", "NEW" if n % 2 else "NEWARK") for n in range(12)]
    first = await _call(epa, SEARCH, city="New", limit=2)
    second = await _call(epa, SEARCH, city="New", limit=9, offset=int(first.page.next_cursor))
    assert _names(first) + _names(second) == [f"SITE {n}" for n in range(1, 12, 2)]


async def test_an_empty_search_says_why(epa: Epa) -> None:
    epa.sites = []
    result = await _call(epa, SEARCH, state="OH", violation="serious")
    assert (result.data["total"], result.page.next_cursor) == (0, None)
    assert "no more sites that fit" in result.data["notes"][-1]
    epa.sites = [ACME]
    result = await _call(epa, SEARCH, state="OH", offset=50)
    assert "past the last match" in result.data["notes"][-1]
    assert result.page.next_cursor is None


async def test_search_refuses_what_echo_cannot_answer(epa: Epa) -> None:
    with pytest.raises(InvalidOptions, match="Give a name"):
        await _call(epa, SEARCH)
    assert epa.asked == []
    epa.error = "Rows Returned would be 518889. Queryset Limit would be exceeded"
    with pytest.raises(InvalidOptions, match="518,889 sites"):
        await _call(epa, SEARCH, state="CA")
    epa.error = "We could not process your query."
    with pytest.raises(UpstreamError, match="could not process"):
        await _call(epa, SEARCH, state="CA")


async def test_rows_of_another_search_are_refused(epa: Epa) -> None:
    epa.paged = 44
    with pytest.raises(UpstreamError, match="mixed up"):
        await _call(epa, SEARCH, state="OH")


async def test_a_lost_column_is_an_error(epa: Epa) -> None:
    epa.dropped = {"FacTotalPenalties", "email_addr", "asgn_public_contact"}
    with pytest.raises(UpstreamError, match="FacTotalPenalties"):
        await _call(epa, SEARCH, state="OH")
    with pytest.raises(UpstreamError, match="email_addr"):
        await _call(epa, WATER)
    with pytest.raises(UpstreamError, match="asgn_public_contact"):
        await _call(epa, CONTACTS)


@pytest.mark.parametrize(
    ("typed", "codes"),
    [
        ("325", ["325"]),
        ("breweries", ["31212"]),
        ("plastics", ["325211", "326", "42461"]),
        ("plastics manufacturer", ["325211", "326"]),
        ("chemical companies", ["325", "4246"]),
        ("factories", ["31", "32", "33"]),
        ("oil refinery", ["32411"]),
        ("wastewater treatment plants", ["22132"]),
        ("utilities", ["22"]),
        ("adhesives", ["32552"]),
        ("warehouses", ["493"]),
        ("warehouse and distribution", ["493"]),
        ("distribution centers", ["493"]),
        ("oil and gas", ["211", "213111", "213112", "23712"]),
        ("oil & gas companies", ["211", "213111", "213112", "23712"]),
        ("farms", ["111", "112"]),
        ("waste", ["562"]),
        ("waste management", ["562"]),
        ("mines", ["212", "213113", "213114", "213115"]),
    ],
)
def test_industry_words_become_codes(typed: str, codes: list[str]) -> None:
    table = {code: name for code, name in INDUSTRIES.items() if code.isdigit()}
    assert epa_facilities._industry(typed, table) == codes


async def test_an_unknown_industry_offers_close_words(epa: Epa) -> None:
    with pytest.raises(InvalidOptions, match="plastic"):
        await _call(epa, SEARCH, industry="plastix")
    with pytest.raises(InvalidOptions, match="not a NAICS"):
        await _call(epa, SEARCH, industry="555")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"state": "Ontario"}),
        (SEARCH, {"city": "--"}),
        (SEARCH, {"name": "!!"}),
        (SEARCH, {"zip": "4550"}),
        (SEARCH, {"limit": 101}),
        (SEARCH, {"within_years": 6}),
        (SEARCH, {"offset": 20_001}),
        (SEARCH, {"state": "OH", "within_years": 2}),
        (SEARCH, {"city": "Houston, TX", "state": "CA"}),
        (WATER, {"city": "Houston, Harris"}),
        (SEARCH, {"unknown": 1}),
        (GET, {"facility_id": "11/../x"}),
        (GET, {"facility_id": "110000000001", "history_limit": 201}),
        (WATER, {"min_people_served": 10, "max_people_served": 5}),
    ],
)
async def test_bad_options_are_refused(epa: Epa, capability: str, options: Any) -> None:
    with pytest.raises(ValidationError):
        await _call(epa, capability, **options)


async def test_one_site_with_its_record(epa: Epa) -> None:
    result = await _call(epa, GET, facility_id="45501cmctn1", history_limit=2)
    data = result.data
    assert epa.params("get_dfr")[0]["p_id"] == "45501CMCTN1"
    assert (data["registry_id"], data["name"]) == ("110000000001", "ACME COATINGS")
    assert data["other_names"] == ["ACME PLANT", "ACME WELL"]
    assert data["industries"] == [{"code": "325510", "name": "Paint Making"}]
    assert [permit["law"] for permit in data["permits"]] == [
        "toxic release reports",
        "drinking water",
    ]
    assert data["permits"][1]["expires_date"] == "2027-07-31"
    assert data["record_by_law"][0]["law"] == "air"
    assert data["record_by_law"][0]["quarters_in_violation_of_12"] == 10
    assert data["record_by_law"][0]["penalties_5_years_usd"] == 5000
    assert [row["type"] for row in data["inspections"]] == ["Newer", "Older"]
    assert data["history_counts"]["inspections"] == 3
    assert any("cut at 2 rows" in note for note in data["notes"])
    assert data["enforcement_actions"][0]["penalty_usd"] == 960_000
    assert (data["federal_cases"], data["violation_notices"]) == ([], [])
    assert data["toxic_releases"][0]["total_lb"] == 4_305_113
    assert data["chemicals_released_lb"] == [
        {"name": "Toluene", "by_year": {"2024": 700, "2023": 1}},
        {"name": "Lead", "by_year": {"2024": 5, "2023": 900}},
    ]
    assert data["waste_water_loads"] == [
        {"name": "Loads (lb/year)", "by_year": {"2025": 30, "2024": 1200}, "permit_id": "OH03"},
        {"name": "Loads (lb/year)", "by_year": {"2025": 7}, "permit_id": "OH04"},
    ]
    assert data["hazardous_waste_amounts"][0]["permit_id"] == "OHD01"
    assert data["waste_water_over_limit"][0]["over_limit_by_quarter"] == {"2023-10-01": "485%"}
    assert data["history_counts"]["waste_water_over_limit"] == 1
    assert data["data_as_of"] == {"TRI": "2026-12-01"}
    assert result.primitives[0].location == "SPRINGFIELD, OH"


async def test_violations_of_all_laws_with_their_dates(epa: Epa) -> None:
    rows = (await _call(epa, GET, facility_id="110000000001")).data["violations"]
    assert [(row["law"], row["about"], row["found_date"]) for row in rows] == [
        ("air", "Sulfur dioxide", "2026-06-23"),
        ("hazardous waste", "Generators - General", "2025-05-12"),
        ("drinking water", "Lead", "2025-04-01"),
        ("air", "Soot", "2024-04-30"),
    ]
    assert [row["resolved_date"] for row in rows] == [None, "2025-06-27", "2025-06-30", None]
    assert (rows[0]["ongoing"], rows[1]["ongoing"], rows[3]["ongoing"]) == (True, False, None)
    assert rows[0]["type"] == "high priority violation"


async def test_site_contacts_come_from_the_newest_report(epa: Epa) -> None:
    epa.plants = [
        _plant(
            "45501CMCTN1",
            "ACME",
            parent_co_name="ACME HOLDINGS INC",
            standardized_foreign_parent_company="ACME WORLD",
        ),
        _plant("45501CMCTN1", "ACME", reporting_year="2001", asgn_public_contact="OLD EXAMPLE"),
    ]
    epa.forms = [_form("45501CMCTN1"), _form("45501CMCTN1", certif_date_signed="2020-01-01")]
    data = (await _call(epa, GET, facility_id="110000000001")).data
    public, signer, water = data["contacts"]
    assert public["name"] == "PAT EXAMPLE"
    assert public["phone"] == "555-555-0100"
    assert public["email"] == "pat@example.org"
    assert public["reporting_year"] == YEAR
    assert str(YEAR) in public["label"]
    assert (signer["title"], signer["signed_date"]) == ("PLANT MANAGER", f"{YEAR + 1}-06-20")
    assert (water["role"], water["name"]) == ("water system administrator", "EXAMPLE, ALEX")
    assert (public["tri_id"], public["plant"]) == ("45501CMCTN1", "ACME")
    assert (signer["tri_id"], signer["plant"]) == ("45501CMCTN1", "ACME")
    assert (water["water_system_id"], water["water_system"]) == ("OH0000001", "EXAMPLE VILLAGE")
    assert data["parent_companies"] == [
        {
            "name": name,
            "tri_id": "45501CMCTN1",
            "plant": "ACME",
            "reporting_year": YEAR,
        }
        for name in ("ACME HOLDINGS INC", "ACME WORLD")
    ]


async def test_a_permit_of_two_sites_names_both(epa: Epa) -> None:
    epa.dfr = {
        "MultipleFRSFacilities": {
            "RegistryIDs": [
                {
                    "RegistryID": "110000000001",
                    "FacilityName": "ACME COATINGS",
                    "FacilityCity": "SPRINGFIELD",
                    "FacilityState": "OH",
                },
                {"RegistryID": "110000000009", "FacilityName": "ACME WELL", "FacilityState": "OH"},
            ]
        }
    }
    with pytest.raises(InvalidOptions, match="belongs to 2 sites") as caught:
        await _call(epa, GET, facility_id="OH0000256")
    assert "110000000001 is ACME COATINGS in SPRINGFIELD, OH." in caught.value.message
    assert "110000000009 is ACME WELL in no listed city, OH." in caught.value.message


async def test_a_site_answers_without_its_contacts(epa: Epa) -> None:
    epa.broken = {"tri_facility_history"}
    data = (await _call(epa, GET, facility_id="110000000001")).data
    assert data["contacts"] == []
    assert any("contacts could not be read" in note for note in data["notes"])
    epa.dfr = {"RegistryID": "110000000002", "Permits": DFR["Permits"][:1], "Notices": {}}
    data = (await _call(epa, GET, facility_id="110000000002")).data
    assert any("no named contact" in note for note in data["notes"])
    assert data["violations"] == []


async def test_an_unknown_site_is_not_found(epa: Epa) -> None:
    epa.error = "ID 999999999999 is invalid."
    with pytest.raises(ResourceNotFound, match="no site"):
        await _call(epa, GET, facility_id="999999999999")


async def test_plant_contacts_by_parent_place_and_industry(epa: Epa) -> None:
    epa.plants = [
        _plant(
            "1A",
            "ZEBRA RESINS",
            parent_co_name="DU PONT DE NEMOURS INC",
            standardized_foreign_parent_company="CEMENTOS ARGOS S A",
        ),
        _plant("2B", "ALPHA FOODS", foreign_parent_co_name="DUPONT KK", zip_code="43001"),
        _plant(
            "3C",
            "BETA RESINS",
            county_name="FRANKLIN",
            mail_name="ARGO",
            parent_co_name="ARGO INC",
            standardized_parent_company="GAMMA HOLDINGS",
        ),
    ]
    epa.codes = [
        {"tri_facility_id": "1A", "naics_code": "325211"},
        {"tri_facility_id": "2B", "naics_code": "311"},
        {"tri_facility_id": "3C", "naics_code": "325211"},
    ]
    assert _names(await _call(epa, CONTACTS, name="DuPont"), "plants") == [
        "ALPHA FOODS",
        "ZEBRA RESINS",
    ]
    assert _names(await _call(epa, CONTACTS, industry="325"), "plants") == [
        "BETA RESINS",
        "ZEBRA RESINS",
    ]
    assert _names(await _call(epa, CONTACTS, name="beta"), "plants") == ["BETA RESINS"]
    assert _names(await _call(epa, CONTACTS, name="Gamma Holdings"), "plants") == ["BETA RESINS"]
    assert _names(await _call(epa, CONTACTS, county="Clark County"), "plants") == [
        "ALPHA FOODS",
        "ZEBRA RESINS",
    ]
    assert _names(await _call(epa, CONTACTS, zip="43001"), "plants") == ["ALPHA FOODS"]
    found = await _call(epa, CONTACTS, name="Argos")
    assert _names(found, "plants") == ["ZEBRA RESINS"]
    assert found.data["plants"][0]["foreign_parent_standard_name"] == "CEMENTOS ARGOS S A"
    result = await _call(epa, CONTACTS, limit=1, offset=1)
    assert (_names(result, "plants"), result.data["total"]) == (["BETA RESINS"], 3)
    assert result.page.next_cursor == "2"
    assert (await _call(epa, CONTACTS, offset=2)).page.next_cursor is None


async def test_a_plant_has_its_contact_signer_and_chemicals(epa: Epa) -> None:
    epa.forms += [
        _form("45501CMCTN1", cas_chem_name="Lead"),
        _form("45501CMCTN1", cas_chem_name=""),
    ]
    result = await _call(epa, CONTACTS, state="OH")
    plant = result.data["plants"][0]
    assert plant["chemicals_reported"] == ["Lead", "Toluene"]
    assert plant["industries"] == [{"code": "325510", "name": None}]
    assert plant["parent_company"] is None
    assert [contact["role"] for contact in plant["contacts"]] == [
        "public contact",
        "signed the report",
    ]
    assert plant["reporting_year"] == YEAR
    assert result.data["reporting_year"] == YEAR
    assert f"/efservice/tri_facility_history/state_abbr/OH/reporting_year/{YEAR}/CSV" in epa.paths()
    assert not any("state_abbr/OH" in p for p in epa.paths() if "submission" in p)
    assert any(f"/beginsWith/{REPORT}/" in path for path in epa.paths())


async def test_a_typed_name_is_never_sent_to_envirofacts(epa: Epa) -> None:
    await _call(epa, CONTACTS, name="Acme Coatings")
    await _call(epa, WATER, name="Example Village")
    assert not any("acme" in p.lower() or "village" in p.lower() for p in epa.paths())


async def test_a_half_finished_year_is_not_used(epa: Epa) -> None:
    epa.count = 9_000
    epa.older = [_plant("9Z", "ACME OLDER", reporting_year=str(YEAR - 1))]
    result = await _call(epa, CONTACTS)
    assert result.data["reporting_year"] == YEAR - 1
    assert _names(result, "plants") == ["ACME OLDER"]


async def test_no_plant_says_what_to_try(epa: Epa) -> None:
    result = await _call(epa, CONTACTS, name="Nobody Works")
    assert result.data["total"] == 0
    assert "facilities.search" in result.data["notes"][-1]
    result = await _call(epa, CONTACTS, offset=9)
    assert "past the last match" in result.data["notes"][-1]


async def test_water_systems_by_size_and_place(epa: Epa) -> None:
    epa.systems = [
        _system("OH1", "SMALL SYSTEM", 900, email_addr=""),
        _system("OH2", "BIG CITY", 90_000, owner_type_code="P"),
        _system("OH3", "MIDDLE TOWN", 9_000, city_name="ST. MARYS"),
    ]
    epa.areas = [
        {"pwsid": "OH1", "county_served": "Clark,Greene", "city_served": "Dayton"},
        {"pwsid": "OH2", "county_served": "Clarke"},
    ]

    async def names(**options: Any) -> list[str]:
        return _names(await _call(epa, WATER, **options), "water_systems")

    assert await names() == ["BIG CITY", "MIDDLE TOWN", "SMALL SYSTEM"]
    assert await names(min_people_served=9_000) == ["BIG CITY", "MIDDLE TOWN"]
    assert await names(max_people_served=9_000) == ["MIDDLE TOWN", "SMALL SYSTEM"]
    assert await names(county="Greene") == ["SMALL SYSTEM"]
    assert await names(county="Clark") == ["SMALL SYSTEM"]
    assert await names(city="Saint Marys") == ["MIDDLE TOWN"]
    assert await names(owner="private") == ["BIG CITY"]
    assert await names(has_email=True) == ["BIG CITY", "MIDDLE TOWN"]
    assert await names(name="bigcity") == ["BIG CITY"]
    result = await _call(epa, WATER, limit=1, offset=1)
    assert (_names(result, "water_systems"), result.page.next_cursor) == (["MIDDLE TOWN"], "2")


@pytest.mark.parametrize(
    ("typed", "served"),
    [
        ("New York", "NEW YORK (C)"),
        ("NYC", "NEW YORK (C)"),
        ("Amherst", "CLARENCE (T), AMHERST (T)"),
        ("Long Branch", "DEAL BORO-1311,LONG BRANCH CITY-1325"),
        ("Jersey City", "JERSEY CITY-0906"),
        ("Ocean", "OCEAN TWP.-1337"),
        ("Weymouth", "WEYMOUTH TWP-.0123"),
        ("Hopewell", "HOPEWELL TWP.1106-"),
        ("La Grange", "LA GRANGE (RR NAME EXAM"),
    ],
)
async def test_a_served_city_matches_without_its_place_code(
    epa: Epa, typed: str, served: str
) -> None:
    epa.areas = [{"pwsid": "OH0000001", "county_served": "Clark", "city_served": served}]
    found = await _call(epa, WATER, city=typed)
    assert _names(found, "water_systems") == ["EXAMPLE VILLAGE"]
    assert (await _call(epa, WATER, city="Branch")).data["total"] == 0


@pytest.mark.parametrize(
    ("typed", "code"),
    [("community", "CWS"), ("school_or_workplace", "NTNCWS"), ("transient", "TNCWS")],
)
async def test_each_water_type_uses_its_code(epa: Epa, typed: str, code: str) -> None:
    await _call(epa, WATER, system_type=typed)
    assert all(f"/pws_type_code/{code}/" in path for path in epa.paths())


async def test_a_water_system_with_its_administrator(epa: Epa) -> None:
    result = await _call(epa, WATER, state="Ohio", system_type="school_or_workplace")
    system = result.data["water_systems"][0]
    assert system["people_served_count"] == 900
    assert (system["type"], system["owner"]) == ("community", "local government")
    assert (system["water_source"], system["sells_to_other_systems"]) == ("groundwater", False)
    assert system["counties_served"] == "Clark"
    contact = system["contact"]
    assert contact["name"] == "EXAMPLE, ALEX"
    assert contact["email"] == "alex@example.org"
    assert contact["phone"] == "555-555-0101"
    assert "may be personal" in contact["label"]
    scope = "primacy_agency_code/OH/pws_type_code/NTNCWS/pws_activity_code/A/CSV"
    assert sorted(epa.paths()) == [
        f"/efservice/geographic_area/{scope}",
        f"/efservice/water_system/{scope}",
    ]


async def test_no_water_system_says_what_to_try(epa: Epa) -> None:
    epa.systems = []
    result = await _call(epa, WATER, city="Dayton")
    assert result.data["water_systems"] == []
    assert "No active water system fits" in result.data["notes"][-1]
    assert any("list no city" in note for note in result.data["notes"])


async def test_large_files_are_read_once(epa: Epa) -> None:
    settings = Settings(_env_file=None)
    http = HttpGateway(settings, transport=httpx.MockTransport(epa), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    for _ in range(2):
        await call_adapter(adapter, WATER, {})
    await http.close()
    assert len(epa.asked) == 2


async def test_a_report_without_its_history_is_not_a_clean_record(epa: Epa) -> None:
    report = {"RegistryID": "110000000002", "Permits": DFR["Permits"][:1]}
    epa.dfr = report
    with pytest.raises(UpstreamError, match="without its history"):
        await _call(epa, GET, facility_id="110000000002")
    epa.dfr = {**report, "FormalActions": {}}
    data = (await _call(epa, GET, facility_id="110000000002")).data
    assert data["enforcement_actions"] == []
    assert any("ECHO sent no AirCompliance" in note for note in data["notes"])
    epa.dfr = {**report, **{name: {} for name in epa_facilities._HISTORY_PARTS}}
    data = (await _call(epa, GET, facility_id="110000000002")).data
    assert data["violations"] == []
    assert not any("ECHO sent no" in note for note in data["notes"])
