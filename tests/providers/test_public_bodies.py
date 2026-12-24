from __future__ import annotations

import io
import json
import re
import zipfile
from xml.sax.saxutils import escape

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.public_bodies import build_adapters

CENSUS_PATH = "/programs-surveys/gus/datasets/2026/gov_units_2026.zip"
DOTGOV_PATH = "/cisagov/dotgov-data/main/current-full.csv"

# Column order copied from the 2026 file.
HEADERS = {
    "General Purpose": (
        "CENSUS_ID_PID6 UNIT_NAME UNIT_TYPE TITLE ADDRESS1 ADDRESS2 CITY STATE ZIP ZIP4 "
        "WEB_ADDRESS POLITICAL_CODE_DESCRIPTION POPULATION POPULATION_SOURCE_YEAR FIPS_STATE "
        "FIPS_COUNTY FIPS_PLACE COUNTY_AREA_NAME ACTIVE"
    ).split(),
    "Special District": (
        "CENSUS_ID_PID6 UNIT_NAME UNIT_TYPE FUNCTION_NAME TITLE ADDRESS1 ADDRESS2 CITY STATE ZIP "
        "ZIP4 WEB_ADDRESS FIPS_STATE FIPS_COUNTY COUNTY_AREA_NAME ACTIVE"
    ).split(),
    "School District": (
        "CENSUS_ID_PID6 UNIT_NAME UNIT_TYPE TITLE ADDRESS1 ADDRESS2 CITY STATE ZIP ZIP4 "
        "WEB_ADDRESS SCHOOL_ENROLLMENT ENROLLMENT_YEAR SCHOOL_LEVEL_DESCRIPTION FIPS_STATE "
        "FIPS_COUNTY COUNTY_AREA_NAME ACTIVE"
    ).split(),
}
HEADERS["DEP School Dist"] = [
    *HEADERS["School District"],
    "PARENT_CENSUS_ID_PID6",
    "PARENT_UNIT_NAME",
]
HEADERS["Public Pension Sys"] = (
    "CENSUS_ID_PID6 UNIT_NAME UNIT_TYPE ACTIVITY_NAME TITLE ADDRESS1 ADDRESS2 CITY STATE ZIP ZIP4 "
    "WEB_ADDRESS FIPS_STATE FIPS_COUNTY COUNTY_AREA_NAME ACTIVE PARENT_CENSUS_ID_PID6 "
    "PARENT_UNIT_NAME"
).split()

BASE = {"CITY": "AUSTIN", "STATE": "TX", "ZIP": "78701", "FIPS_STATE": "48", "ACTIVE": "Y"}
BASE |= {"FIPS_COUNTY": "453", "COUNTY_AREA_NAME": "TRAVIS", "ADDRESS1": "PO BOX 10"}
COUNTY = {"UNIT_TYPE": "1 - COUNTY", "POLITICAL_CODE_DESCRIPTION": "COUNTY"}
CITY = {"UNIT_TYPE": "2 - MUNICIPAL", "POLITICAL_CODE_DESCRIPTION": "CITY"}
TOWN = {"UNIT_TYPE": "3 - TOWNSHIP", "POLITICAL_CODE_DESCRIPTION": "TOWN"}
SPECIAL = {"UNIT_TYPE": "4 - SPECIAL DISTRICT"}
SCHOOL = {
    "UNIT_TYPE": "5 - SCHOOL DISTRICT OR EDUCATIONAL SERVICE AGENCY",
    "SCHOOL_LEVEL_DESCRIPTION": "03 - ELEMENTARY AND SECONDARY",
    "ENROLLMENT_YEAR": "2024",
}
PENSION = {"ACTIVITY_NAME": "X1 - PUBLIC EMPLOYEES RETIREMENT SYSTEMS"}


def _row(unit_id: str, name: str, *parts: dict, **cells: object) -> dict:
    row = {**BASE, "CENSUS_ID_PID6": unit_id, "UNIT_NAME": name, "TITLE": "CLERK"}
    for part in parts:
        row |= part
    if "POLITICAL_CODE_DESCRIPTION" in row:
        row |= {"POPULATION": "0", "POPULATION_SOURCE_YEAR": "2024", "FIPS_PLACE": "05000"}
    return row | cells


def _sheets() -> dict[str, list[dict]]:
    return {
        "General Purpose": [
            _row(
                "191593",
                "COUNTY OF TRAVIS",
                COUNTY,
                ADDRESS2="STE B",
                ZIP4="1748",
                TITLE="ADMINISTRATOR",
                WEB_ADDRESS="HTTP://www.TravisCounty.example.org/",
                POPULATION="1,363,767",
                FIPS_PLACE="99453",
            ),
            _row(
                "100002",
                "CITY OF AUSTIN",
                CITY,
                POPULATION="979,882",
                WEB_ADDRESS="www.traviscounty.example.org/austin",
            ),
            _row("100003", "CITY OF ST LOUIS", CITY, POPULATION="279,695", STATE="MO")
            | {"FIPS_STATE": "29", "COUNTY_AREA_NAME": "ST LOUIS CITY", "CITY": "SAINT LOUIS"},
            _row("100004", "COUNTY OF ST LOUIS", COUNTY, POPULATION="992,929", STATE="MO")
            | {"FIPS_STATE": "29", "COUNTY_AREA_NAME": "ST LOUIS", "CITY": "CLAYTON"},
            _row("100005", "CITY OF PHILADELPHIA", CITY, STATE="PA", FIPS_STATE="42")
            | {"COUNTY_AREA_NAME": "PHILADELPHIA CITY", "POPULATION": "1,573,916"},
            # A dormant town, whose mail goes to another state.
            _row("100006", "TOWN OF MCDONALD ", TOWN, ACTIVE="N", STATE="OK")
            | {"POPULATION_SOURCE_YEAR": "2010", "WEB_ADDRESS": "mayor@example.org"},
        ],
        "Special District": [
            _row(
                "200001",
                "TRAVIS COUNTY MUD 5",
                SPECIAL,
                FUNCTION_NAME="99 - OTHER MULTI-FUNCTION DISTRICTS",
                TITLE="JANE EXAMPLE, TREASURER",
                WEB_ADDRESS="http://www.manager.example.com",
            ),
            _row(
                "200002",
                "HILL COUNTRY WATER SUPPLY DIST",
                SPECIAL,
                FUNCTION_NAME="91 - WATER SUPPLY UTILITY",
                WEB_ADDRESS="http://www.manager.example.com/hill",
            ),
            _row(
                "200003",
                "LAKEWAY FIRE AND WATER DISTRICT",
                SPECIAL,
                FUNCTION_NAME="96 - FIRE PROTECTION AND WATER SUPPLY",
                WEB_ADDRESS="http://www./lakeway.example.org",
                ADDRESS1="PO BOX 7 ATTN: JANE EXAMPLE",
            ),
            _row("200004", "WATERLOO CEMETERY", SPECIAL, FUNCTION_NAME="02 - CEMETERIES")
            | {"ADDRESS1": None, "CITY": None, "STATE": None, "ZIP": None, "ZIP4": None},
        ],
        "School District": [
            _row(
                "300001",
                "AUSTIN IND SCH DIST 901",
                SCHOOL,
                SCHOOL_ENROLLMENT="72,739",
                WEB_ADDRESS="https://www.austinschools.example.org/index.html",
            ),
            _row("300002", "BLUE SCH DIST 22", SCHOOL, SCHOOL_ENROLLMENT=None),
        ],
        "DEP School Dist": [
            _row(
                "400001",
                "ST LOUIS CO SCHS",
                SCHOOL,
                UNIT_TYPE="1 - COUNTY",
                SCHOOL_ENROLLMENT="1,200",
                STATE="MO",
                FIPS_STATE="29",
                PARENT_CENSUS_ID_PID6="100004",
                PARENT_UNIT_NAME="ST LOUIS",
            ),
        ],
        "Public Pension Sys": [
            _row(
                "500001",
                "TX EMPLOYEES' RETIREMENT SYSTEM (ERS)",
                PENSION,
                UNIT_TYPE="0 - STATE",
                TITLE=None,
                ZIP=8701,
                FIPS_COUNTY=None,
                COUNTY_AREA_NAME=None,
                PARENT_CENSUS_ID_PID6="999999",
                PARENT_UNIT_NAME="TEXAS",
            ),
        ],
    }


def _letter(index: int) -> str:
    return chr(65 + index)


def _census_zip(sheets: dict[str, list[dict]], *, drop: str = "", doctype: str = "") -> bytes:
    """Write the parts of a workbook that the real file has: shared strings and five sheets."""
    strings: dict[str, int] = {}
    space = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    names = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    book_file = io.BytesIO()
    with zipfile.ZipFile(book_file, "w") as book:
        listing = relations = ""
        for number, (name, rows) in enumerate(sheets.items(), 1):
            header = [column for column in HEADERS[name] if column != drop]
            body = ""
            for at, row in enumerate([dict(zip(header, header, strict=True)), *rows], 1):
                body += f'<row r="{at}">'
                for index, column in enumerate(header):
                    value, cell = row.get(column), f"{_letter(index)}{at}"
                    if isinstance(value, int):
                        body += f'<c r="{cell}" s="1"><v>{value}</v></c>'
                    elif value is None:
                        body += f'<c r="{cell}" s="1"/>'
                    else:
                        place = strings.setdefault(value, len(strings))
                        body += f'<c r="{cell}" s="1" t="s"><v>{place}</v></c>'
                body += "</row>"
            book.writestr(
                f"xl/worksheets/sheet{number}.xml",
                f'<?xml version="1.0"?>{doctype}<worksheet {space}><sheetData>{body}</sheetData>'
                "</worksheet>",
            )
            listing += f'<sheet name="{name}" sheetId="{number + 2}" r:id="rId{number}"/>'
            relations += (
                f'<Relationship Id="rId{number}" Type="worksheet" '
                f'Target="worksheets/sheet{number}.xml"/>'
            )
        book.writestr(
            "xl/workbook.xml", f"<workbook {space} {names}><sheets>{listing}</sheets></workbook>"
        )
        book.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{relations}</Relationships>",
        )
        text = "".join(f'<si><t xml:space="preserve">{escape(s)}</t></si>' for s in strings)
        book.writestr("xl/sharedStrings.xml", f"<sst {space}>{text}</sst>")
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Govt_Units_2026_Final.xlsx", book_file.getvalue())
        archive.writestr("Government_Units_List_Documentation_2026.pdf", b"%PDF-1.7")
    return outer.getvalue()


DOTGOV_HEADER = (
    "Domain name,Domain type,Organization name,Suborganization name,City,State,"
    "Security contact email"
)
DOTGOV_CSV = f"""{DOTGOV_HEADER}
traviscountytx.gov,County,Travis County Information Technology Services,,Austin,TX,sec@example.org
austintexas.gov,City,City of Austin,,Austin,TX,(blank)
austinmn.gov,City,City of Austin,,Austin,MN,it@example.org
cavc.gov,Federal - Judicial,Administrative Office of the United States Courts,\
"Court of Appeals, Veterans",Washington,DC,soc@example.org
gsa.gov,Federal - Executive,General Services Administration,,Washington,DC,gsa@example.org
stpaul.gov,City,City of Saint Paul,,St. Paul,MN,st@example.org
watervillewa.gov,City,Town of Waterville,helpdesk@example.org,Waterville,WA,w@example.org
cameroncopa.gov,County,County of Cameron,,,,c@example.org
"""


class Upstream:
    def __init__(self, *, census: bytes = b"", dotgov: str = DOTGOV_CSV, status: int = 200):
        self.census = census or _census_zip(_sheets())
        self.dotgov = dotgov
        self.status = status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, text="down")
        body = self.census if request.url.host == "www2.census.gov" else self.dotgov.encode()
        found = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers["range"])
        assert found
        part = body[int(found[1]) : int(found[2]) + 1]
        return httpx.Response(
            206,
            content=part,
            headers={
                "Content-Range": f"bytes {found[1]}-{int(found[1]) + len(part) - 1}/{len(body)}",
                "Last-Modified": "Tue, 15 Sep 2026 14:08:55 GMT",
            },
        )


def _adapters(settings, upstream: Upstream):
    settings = settings.model_copy(update={"max_retries": 0})
    http = HttpGateway(settings, transport=httpx.MockTransport(upstream), resolve_dns=False)
    return build_adapters(settings, http)


@pytest.fixture
def census(settings):
    adapter = _adapters(settings, Upstream())[0]

    async def search(**options):
        return await call_adapter(adapter, "units.search", options)

    return search


@pytest.fixture
def dotgov(settings):
    adapter = _adapters(settings, Upstream())[1]

    async def search(**options):
        return await call_adapter(adapter, "domains.search", options)

    return search


def _ids(result) -> list[str]:
    return [row["census_government_id"] for row in result.data["units"]]


def _domains(result) -> list[str]:
    return [row["domain"] for row in result.data["domains"]]


async def test_a_county_row_is_normalized(settings) -> None:
    upstream = Upstream()
    adapter = _adapters(settings, upstream)[0]
    result = await call_adapter(
        adapter, "units.search", {"query": "travis COUNTY", "unit_type": "county"}
    )

    assert [(r.url.host, r.url.path) for r in upstream.requests] == [
        ("www2.census.gov", CENSUS_PATH)
    ]
    source = f"https://www2.census.gov{CENSUS_PATH}"
    assert result.data["units"] == [
        {
            "name": "County of Travis",
            "published_name": "COUNTY OF TRAVIS",
            "unit_type": "county",
            "government_form": "County",
            "function": None,
            "school_level": None,
            "state": "TX",
            "county": "Travis",
            "address": "PO BOX 10 STE B, AUSTIN, TX 78701-1748",
            "address_note": None,
            "city": "Austin",
            "website": "http://www.traviscounty.example.org/",
            "domain": "traviscounty.example.org",
            "website_note": None,
            "population": 1363767,
            "population_year": 2024,
            "enrollment": None,
            "enrollment_year": None,
            "contact_title": "ADMINISTRATOR",
            "contact_title_note": None,
            "active": True,
            "parent_name": None,
            "parent_type": None,
            "parent_census_government_id": None,
            "census_government_id": "191593",
            "state_fips": "48",
            "county_fips": "48453",
            "place_fips": None,
            "county_subdivision_fips": None,
            "source_sheet": "General Purpose",
            "source_url": source,
        }
    ]
    assert result.data["count"] == result.data["total"] == 1
    assert result.data["file_published"] == "2026-09-15"
    assert "2026-06-30" in result.data["file_period"]
    assert "no phone, email or budget" in result.data["note"]
    assert result.source_urls == [source]
    item = result.primitives[0]
    assert item.kind == "organization"
    assert item.id == "census-government-units:191593"
    assert item.legal_name is None
    assert item.location == "Austin, TX"
    assert item.headquarters == "PO BOX 10 STE B, AUSTIN, TX 78701-1748"
    assert item.website == "http://www.traviscounty.example.org/"
    assert item.industry == "County government"
    assert item.identifiers == {
        "census_government_id": "191593",
        "state_fips": "48",
        "county_fips": "48453",
        "domain": "traviscounty.example.org",
    }
    assert item.attributes["population"] == 1363767
    assert item.attributes["population_year"] == 2024
    assert "enrollment" not in item.attributes


async def test_the_file_is_read_once(settings) -> None:
    upstream = Upstream()
    adapter = _adapters(settings, upstream)[0]
    for _ in range(3):
        await call_adapter(adapter, "units.search", {"state": "TX"})
    assert len(upstream.requests) == 1


async def test_shared_and_broken_websites_do_not_become_a_domain(census) -> None:
    rows = {
        row["census_government_id"]: row
        for row in (await census(state="TX", active_only=False, limit=100)).data["units"]
    }
    # The city lists a page on the county's site.
    assert rows["100002"]["website"] == "http://www.traviscounty.example.org/austin"
    assert rows["100002"]["domain"] is None
    alone = "Not confirmed as this body's own site."
    assert rows["100002"]["website_note"] == f"{alone} 1 other public body lists it."
    # Two districts share a manager's site.
    assert rows["200001"]["domain"] is None
    assert rows["200002"]["domain"] is None
    assert rows["200003"]["website"] is None
    assert "http://www./lakeway.example.org" in rows["200003"]["website_note"]
    assert rows["300001"]["domain"] == "austinschools.example.org"
    assert rows["100006"]["website"] is None
    assert "email" in rows["100006"]["website_note"]


async def test_people_and_mailboxes_are_left_out(census) -> None:
    result = await census(state="TX", active_only=False, limit=100)
    rows = {row["census_government_id"]: row for row in result.data["units"]}
    assert rows["200001"]["contact_title"] is None
    assert "left out" in rows["200001"]["contact_title_note"]
    assert rows["200003"]["address"] == "PO BOX 7, AUSTIN, TX 78701"
    assert rows["500001"]["contact_title"] is None
    assert rows["500001"]["contact_title_note"] is None
    printed = result.model_dump_json()
    assert "JANE" not in printed.upper()
    assert "@" not in printed


async def test_blank_cells_stay_null_and_zero_stays_zero(census) -> None:
    rows = {
        row["census_government_id"]: row
        for row in (await census(state="TX", active_only=False, limit=100)).data["units"]
    }
    assert rows["300002"]["enrollment"] is None
    assert rows["200004"]["address"] is None
    assert rows["200004"]["city"] is None
    assert rows["200004"]["state"] == "TX"
    town = rows["100006"]
    assert (town["name"], town["published_name"]) == ("Town of McDonald", "TOWN OF MCDONALD")
    assert (town["population"], town["population_year"]) == (0, 2010)
    assert town["active"] is False
    assert town["state"] == "TX"
    assert town["address"].endswith("OK 78701")
    assert town["county_subdivision_fips"] == "4845305000"
    pension = rows["500001"]
    assert pension["name"] == "TX Employees' Retirement System (ERS)"
    # The workbook holds this ZIP as a number, which loses its leading zero.
    assert pension["address"].endswith("TX 08701")
    assert (pension["parent_name"], pension["parent_type"]) == ("Texas", "state")
    assert pension["county_fips"] is None


async def test_name_words_match_whole_words_in_any_order(census) -> None:
    assert _ids(await census(query="independent school district austin")) == ["300001"]
    assert _ids(await census(query="Austin ISD")) == ["300001"]
    assert _ids(await census(query="supply water")) == ["200002"]
    # A fragment such as Waterloo is a different word.
    assert "200004" not in _ids(await census(query="water"))
    assert _ids(await census(query="Saint Louis county")) == ["100004", "400001"]
    assert _ids(await census(query="St. Louis", unit_type="municipality")) == ["100003"]


async def test_filters(census) -> None:
    assert _ids(await census(function="water")) == ["200002", "200003"]
    assert _ids(await census(function="fire")) == ["200003"]
    between = await census(min_population=979_882, max_population=1_363_767)
    assert _ids(between) == ["191593", "100004", "100002"]
    assert _ids(await census(min_enrollment=1)) == ["300001", "400001"]
    assert _ids(await census(max_enrollment=1_200)) == ["400001"]
    assert _ids(await census(county="St. Louis County", state="mo")) == ["100004"]
    assert _ids(await census(county="st louis city", state="MO")) == ["100003"]
    assert _ids(await census(county="Philadelphia", state="PA")) == ["100005"]
    assert _ids(await census(city="st. louis")) == ["100003"]


async def test_dormant_bodies_and_dependent_schools_are_announced(census) -> None:
    towns = await census(unit_type="township")
    assert towns.data["units"] == []
    assert towns.data["total"] == 0
    assert "1 dormant left out" in towns.data["note"]
    assert _ids(await census(unit_type="township", active_only=False)) == ["100006"]

    schools = await census(unit_type="school_district", state="MO")
    assert schools.data["total"] == 0
    assert "dependent_school_district" in schools.data["note"]
    dependent = await census(unit_type="dependent_school_district", state="MO")
    row = dependent.data["units"][0]
    assert row["parent_name"] == "County of St Louis"
    assert row["parent_type"] == "county"
    assert row["parent_census_government_id"] == "100004"


async def test_order_and_pages(census) -> None:
    everything = _ids(await census(state="TX", limit=100))
    assert everything[:3] == ["191593", "100002", "300001"]
    seen, offset = [], 0
    while True:
        result = await census(state="TX", limit=4, offset=offset)
        seen += _ids(result)
        assert result.page.total == len(everything) == result.data["total"]
        if result.page.next_cursor is None:
            break
        offset = int(result.page.next_cursor)
    assert seen == everything
    names = [row["published_name"] for row in (await census(state="TX", sort="name")).data["units"]]
    assert names == sorted(names)
    assert _ids(await census(state="TX", sort="enrollment"))[0] == "300001"
    past = await census(state="TX", offset=1000)
    assert past.data["count"] == 0
    assert past.page.next_cursor is None


async def test_primitive_ids_are_unique(census) -> None:
    result = await census(min_population=0, active_only=False, limit=100)
    ids = [item.id for item in result.primitives]
    assert len(ids) == len(set(ids)) == 6


async def test_no_match_is_empty_with_a_reason(census) -> None:
    result = await census(query="nowhere")
    assert result.data["units"] == []
    assert result.primitives == []
    assert result.page.total == 0
    assert "50 states" in result.data["note"]


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"limit": 5},
        {"query": "!!"},
        {"query": "of the"},
        {"state": "ZZ"},
        {"state": "Texas"},
        {"unit_type": "tribe"},
        {"function": "water", "unit_type": "county"},
        {"min_population": 5, "max_population": 4},
        {"min_population": 5, "unit_type": "school_district"},
        {"min_population": 5, "min_enrollment": 5},
        {"min_enrollment": 5, "function": "fire"},
        {"state": "TX", "limit": 101},
        {"state": "TX", "offset": -1},
        {"state": "TX", "phone": "x"},
    ],
)
async def test_census_options_are_checked(census, options) -> None:
    with pytest.raises(ValidationError):
        await census(**options)


@pytest.mark.parametrize("column", ["WEB_ADDRESS", "POPULATION_SOURCE_YEAR", "FUNCTION_NAME"])
async def test_a_missing_census_column_is_named(settings, column) -> None:
    upstream = Upstream(census=_census_zip(_sheets(), drop=column))
    with pytest.raises(UpstreamError, match=column):
        await call_adapter(_adapters(settings, upstream)[0], "units.search", {"state": "TX"})


async def test_a_changed_or_broken_workbook_is_an_error(settings) -> None:
    fewer = {name: rows for name, rows in _sheets().items() if name != "Public Pension Sys"}
    emptied = _sheets() | {"School District": []}
    repeated = _sheets()
    repeated["School District"][0]["CENSUS_ID_PID6"] = "191593"
    renamed = _sheets()
    renamed["General Purpose"][0]["UNIT_TYPE"] = "7 - REGION"
    broken = {
        "Public Pension Sys": _census_zip(fewer),
        "no rows": _census_zip(emptied),
        "repeats an ID": _census_zip(repeated),
        "new UNIT_TYPE": _census_zip(renamed),
        "document type": _census_zip(_sheets(), doctype="<!DOCTYPE worksheet>"),
        "could not be read": b"<html>not a zip</html>",
    }
    for message, content in broken.items():
        adapter = _adapters(settings, Upstream(census=content))[0]
        with pytest.raises(UpstreamError, match=message):
            await call_adapter(adapter, "units.search", {"state": "TX"})


async def test_a_function_the_file_stops_using_is_an_error(census) -> None:
    with pytest.raises(UpstreamError, match="52"):
        await census(function="library")


async def test_publisher_errors_are_raised(settings) -> None:
    for adapter, capability in zip(
        _adapters(settings, Upstream(status=503)), ("units.search", "domains.search"), strict=True
    ):
        with pytest.raises(UpstreamError):
            await call_adapter(adapter, capability, {"state": "TX"})


async def test_a_domain_row_is_normalized(settings) -> None:
    upstream = Upstream()
    adapter = _adapters(settings, upstream)[1]
    result = await call_adapter(adapter, "domains.search", {"query": "united states courts"})

    assert [(r.url.host, r.url.path) for r in upstream.requests] == [
        ("raw.githubusercontent.com", DOTGOV_PATH)
    ]
    page = "https://github.com/cisagov/dotgov-data/blob/main/current-full.csv"
    assert result.data["domains"] == [
        {
            "domain": "cavc.gov",
            "organization": "Administrative Office of the United States Courts",
            "suborganization": "Court of Appeals, Veterans",
            "domain_type": "Federal - Judicial",
            "city": "Washington",
            "state": "DC",
            "website": "https://cavc.gov",
            "source_url": page,
        }
    ]
    assert result.source_urls == [page, f"https://raw.githubusercontent.com{DOTGOV_PATH}"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", result.data["read_on"])
    item = result.primitives[0]
    assert item.kind == "organization"
    assert item.id == "dotgov-domains:cavc.gov"
    assert item.identifiers == {"domain": "cavc.gov"}
    assert item.website == "https://cavc.gov"
    assert item.industry == "Federal - Judicial"
    assert item.location == "Washington, DC"
    assert item.attributes["suborganization"] == "Court of Appeals, Veterans"


async def test_no_email_ever_leaves_the_registry(dotgov) -> None:
    found = 0
    for kind in ("city", "county", "federal"):
        result = await dotgov(domain_type=kind, limit=100)
        found += result.data["count"]
        assert "@" not in result.model_dump_json()
    assert found == DOTGOV_CSV.count("\n") - 1
    assert "@" not in json.dumps((await dotgov(domain="watervillewa.gov")).data)


async def test_domain_filters(dotgov) -> None:
    assert _domains(await dotgov(query="City of AUSTIN")) == ["austinmn.gov", "austintexas.gov"]
    assert _domains(await dotgov(query="austin", state="tx")) == ["austintexas.gov"]
    assert _domains(await dotgov(query="Austin Texas")) == ["austintexas.gov"]
    assert _domains(await dotgov(query="Austin, TX")) == ["austintexas.gov"]
    assert _domains(await dotgov(query="GSA.gov")) == ["gsa.gov"]
    assert _domains(await dotgov(query="water")) == []
    assert _domains(await dotgov(query="county travis")) == ["traviscountytx.gov"]
    assert _domains(await dotgov(domain="https://www.AustinTexas.gov/council?x=1")) == [
        "austintexas.gov"
    ]
    assert _domains(await dotgov(domain="austintexas.gov", state="MN")) == []
    assert _domains(await dotgov(city="saint paul")) == ["stpaul.gov"]
    assert _domains(await dotgov(domain_type="federal")) == ["cavc.gov", "gsa.gov"]
    assert _domains(await dotgov(domain_type="federal_executive")) == ["gsa.gov"]


async def test_blank_registry_cells_stay_null(dotgov) -> None:
    result = await dotgov(domain="cameroncopa.gov")
    row = result.data["domains"][0]
    assert (row["city"], row["state"], row["suborganization"]) == (None, None, None)
    assert result.primitives[0].location is None


async def test_registry_pages(dotgov) -> None:
    first = await dotgov(domain_type="city", limit=3)
    assert first.page.total == 4
    assert first.page.next_cursor == "3"
    last = await dotgov(domain_type="city", limit=3, offset=3)
    assert last.page.next_cursor is None
    assert _domains(first) + _domains(last) == [
        "austinmn.gov",
        "austintexas.gov",
        "stpaul.gov",
        "watervillewa.gov",
    ]
    exact = await dotgov(domain_type="city", limit=4)
    assert exact.page.next_cursor is None


async def test_registry_no_match(dotgov) -> None:
    result = await dotgov(domain="nobody-has-this.gov")
    assert (result.data["domains"], result.data["total"]) == ([], 0)
    assert result.data["note"].startswith("No registered .gov domain")


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"domain": "phila.org"},
        {"domain": "phila.gov.example.org"},
        {"domain_type": "City of"},
        {"state": "XX"},
        {"query": "--"},
        {"state": "TX", "limit": 0},
        {"state": "TX", "email": "x"},
    ],
)
async def test_registry_options_are_checked(dotgov, options) -> None:
    with pytest.raises(ValidationError):
        await dotgov(**options)


async def test_a_changed_or_broken_registry_file_is_an_error(settings) -> None:
    broken = {
        "column State": DOTGOV_CSV.replace(",State,", ",Region,", 1),
        "no rows": DOTGOV_HEADER + "\n",
        "line 2 has 3 columns": DOTGOV_HEADER + "\na.gov,City,City of A\n",
        "no domain or type": DOTGOV_HEADER + "\n,City,City of A,,A,TX,\n",
        "domain type Tribal": None,
    }
    for message, text in broken.items():
        adapter = _adapters(settings, Upstream(dotgov=text or DOTGOV_CSV))[1]
        with pytest.raises(UpstreamError, match=message):
            await call_adapter(adapter, "domains.search", {"domain_type": "tribal"})


def test_descriptors_are_complete(settings) -> None:
    for adapter in _adapters(settings, Upstream()):
        described = adapter.descriptor
        assert described.homepage.startswith("https://")
        assert described.license and described.attribution
        assert adapter.primitive_capabilities() == {c.id for c in described.capabilities}
        for capability in described.capabilities:
            for name, field in capability.input_model.model_fields.items():
                assert field.description, name


async def test_a_site_claimed_by_equals_or_hosted_elsewhere_has_no_domain(settings) -> None:
    sheets = _sheets()
    sheets["General Purpose"] += [
        _row("100007", "CITY OF ALPHA", CITY, WEB_ADDRESS="http://twocities.example.org"),
        _row("100008", "CITY OF BRAVO", CITY, WEB_ADDRESS="http://twocities.example.org/"),
        _row("100009", "CITY OF CHARLIE", CITY, WEB_ADDRESS="http://isp.example.net/~chas/"),
        _row("100010", "CITY OF DELTAVILLE", CITY, WEB_ADDRESS="deltaville.example.net/home/a"),
    ]
    adapter = _adapters(settings, Upstream(census=_census_zip(sheets)))[0]
    result = await call_adapter(adapter, "units.search", {"unit_type": "municipality"})
    domains = {row["census_government_id"]: row["domain"] for row in result.data["units"]}
    assert domains["100007"] is domains["100008"] is domains["100009"] is None
    assert domains["100010"] == "deltaville.example.net"


def _adapter(settings, sheets: dict[str, list[dict]]):
    return _adapters(settings, Upstream(census=_census_zip(sheets)))[0]


async def _rows(settings, sheet: str, *rows: dict, **options) -> dict[str, dict]:
    """Add rows to one sheet and return what a search over the whole of Texas shows of them."""
    sheets = _sheets()
    sheets[sheet] += rows
    options = {"state": "TX", "active_only": False, "limit": 100} | options
    result = await call_adapter(_adapter(settings, sheets), "units.search", options)
    return {row["census_government_id"]: row for row in result.data["units"]}


def _district(unit_id: str, name: str, code: str, **cells: object) -> dict:
    return _row(unit_id, name, SPECIAL, FUNCTION_NAME=f"{code} - ANY LABEL", **cells)


@pytest.mark.parametrize(
    ("cells", "address"),
    [
        # The first line is a person and the second a home.
        ({"ADDRESS1": "MARY A EXAMPLE", "ADDRESS2": "12 WOODRIDGE CIRCLE"}, ""),
        ({"ADDRESS1": "MARY A EXAMPLE 12 WOODRIDGE CIRCLE"}, ""),
        ({"ADDRESS1": "MARY EXAMPLE", "ADDRESS2": "PO BOX 38"}, "PO BOX 38, "),
        ({"ADDRESS1": "C/O EXAMPLE", "ADDRESS2": "12 OAK ST"}, ""),
        ({"ADDRESS1": "MARY EXAMPLE PO BOX 38"}, "PO BOX 38, "),
        ({"ADDRESS1": "MARY EXAMPLE", "ADDRESS2": "100 MAIN ST STE 4"}, ""),
    ],
)
async def test_a_name_in_the_address_is_cut(settings, cells, address) -> None:
    unit = _district("210001", "ZALDA DISTRICT 801", "86", TITLE="PRESIDENT", **cells)
    row = (await _rows(settings, "Special District", unit))["210001"]
    assert row["address"] == f"{address}AUSTIN, TX 78701"
    assert "left out" in row["address_note"]
    assert "EXAMPLE" not in json.dumps(row)


@pytest.mark.parametrize("line", ["PO BOX 38 ATTN MARY EXAMPLE", "PO BOX 38 % MARY EXAMPLE"])
async def test_a_whole_box_beside_a_name_needs_no_note(settings, line) -> None:
    unit = _district("210001", "ZALDA DISTRICT 801", "86", ADDRESS1=line)
    row = (await _rows(settings, "Special District", unit))["210001"]
    assert row["address"] == "PO BOX 38, AUSTIN, TX 78701"
    assert row["address_note"] is None


OWN = {"WEB_ADDRESS": "http://www.elmwood.example.org"}
STAFF = {"TITLE": "GENERAL MANAGER"}


@pytest.mark.parametrize(
    ("sheet", "row", "shown"),
    [
        # A county, city or school system of some size has an office.
        ("General Purpose", _row("120001", "COUNTY OF ELMWOOD", COUNTY, POPULATION="1,500"), True),
        ("General Purpose", _row("120001", "COUNTY OF ELMWOOD", COUNTY, POPULATION="400"), False),
        ("General Purpose", _row("120001", "CITY OF ELMWOOD", CITY, POPULATION="1,500"), True),
        ("General Purpose", _row("120001", "CITY OF ELMWOOD", CITY, POPULATION="1,499"), False),
        (
            "School District",
            _row("120001", "ELMWOOD SCH DIST", SCHOOL, SCHOOL_ENROLLMENT="100"),
            True,
        ),
        (
            "School District",
            _row("120001", "ELMWOOD SCH DIST", SCHOOL, SCHOOL_ENROLLMENT="9"),
            False,
        ),
        # The clerk of a small place often lists a home, even beside a site of its own.
        ("General Purpose", _row("120001", "CITY OF ELMWOOD", CITY, OWN), False),
        ("General Purpose", _row("120001", "CITY OF ELMWOOD", CITY, OWN, STAFF), True),
        ("General Purpose", _row("120001", "TOWN OF ELMWOOD", TOWN, POPULATION="9,000"), False),
        ("General Purpose", _row("120001", "TOWN OF ELMWOOD", TOWN, OWN, POPULATION="9,000"), True),
        ("General Purpose", _row("120001", "TOWN OF ELMWOOD", TOWN, OWN, POPULATION="900"), False),
        ("General Purpose", _row("120001", "TOWN OF ELMWOOD", TOWN, OWN, STAFF), True),
        # A district needs a site of its own and staff, whatever it does.
        ("Special District", _district("120001", "ELMWOOD HOUSING AGENCY", "50"), False),
        (
            "Special District",
            _district("120001", "ELMWOOD AIRPORT", "01", TITLE="TREASURER"),
            False,
        ),
        ("Special District", _district("120001", "ELMWOOD LIBRARY", "52", **STAFF), False),
        ("Special District", _district("120001", "ELMWOOD LIBRARY", "52", **OWN), False),
        ("Special District", _district("120001", "ELMWOOD LIBRARY", "52", **OWN, **STAFF), True),
        ("Special District", _district("120001", "OAK MANOR", "50", **OWN, **STAFF), False),
        ("Special District", _district("120001", "ELMWOOD ROADS", "44", **OWN, **STAFF), False),
        (
            "Public Pension Sys",
            _row("120001", "ELMWOOD PLAN", PENSION, UNIT_TYPE="0 - STATE"),
            False,
        ),
        ("Public Pension Sys", _row("120001", "ELMWOOD PLAN", PENSION, OWN, STAFF), True),
    ],
)
async def test_a_street_that_may_be_a_home_is_left_out(settings, sheet, row, shown) -> None:
    row = {"UNIT_TYPE": "2 - MUNICIPAL"} | row | {"ADDRESS1": "12 WOODRIDGE CIR", "ZIP4": "1234"}
    found = (await _rows(settings, sheet, row))["120001"]
    whole, cut = "12 WOODRIDGE CIR, AUSTIN, TX 78701-1234", "AUSTIN, TX 78701"
    assert found["address"] == (whole if shown else cut)
    assert (found["address_note"] is None) is shown


async def test_a_large_city_shows_no_home_and_a_small_body_keeps_its_box(settings) -> None:
    big = {"POPULATION": "90,000"}
    shown = await _rows(
        settings,
        "General Purpose",
        _row("120001", "CITY OF ELM", CITY, **big, ADDRESS1="12 OAK ST APT 3"),
        _row("120002", "CITY OF ASH", CITY, **big, ADDRESS1="MARY EXAMPLE 12 OAK ST"),
        _row("120003", "TOWN OF FIR", TOWN, ADDRESS1="12 OAK ST", ADDRESS2="PO BOX 3"),
        # A neighbor with an office at the same street proves nothing about this one.
        _row("120004", "CITY OF YEW", CITY, **big, ADDRESS1="7 PINE LN"),
        _row("120005", "TOWN OF YEW", TOWN, ADDRESS1="7 PINE LN"),
    )
    assert [shown[f"12000{n}"]["address"] for n in range(1, 6)] == [
        "AUSTIN, TX 78701",
        "AUSTIN, TX 78701",
        "PO BOX 3, AUSTIN, TX 78701",
        "7 PINE LN, AUSTIN, TX 78701",
        "AUSTIN, TX 78701",
    ]


@pytest.mark.parametrize(
    "title",
    [
        "GEN MANAGER",
        "SUPT OF SCHS",
        "POLICE JURY PRESIDENT",
        "CHIEF OPERATING OFFICER",
        "ATTORNEYS",
        "ACCOUNTANT III",
        "GRANTS COORDINATOR",
        "PURCHASING MANAGER",
        "ACCOUNTS PAYABLE",
        "REGISTRAR",
        "C F O",
        "SUPERINTENDENT S OFFICE",
        "HUMAN RESOURCES",
        "TRAVIS COUNTY CLERK",
    ],
)
async def test_office_titles_are_shown(settings, title) -> None:
    rows = await _rows(settings, "General Purpose", _row("130001", "CITY OF X", CITY, TITLE=title))
    assert rows["130001"]["contact_title"] == title
    assert rows["130001"]["contact_title_note"] is None


@pytest.mark.parametrize(
    "title", ["MARY EXAMPLE", "CLERK MARY EXAMPLE", "HUMAN EXAMPLE", "TRAVIS", "M A EXAMPLE"]
)
async def test_other_titles_are_left_out(settings, title) -> None:
    rows = await _rows(settings, "General Purpose", _row("130001", "CITY OF X", CITY, TITLE=title))
    assert rows["130001"]["contact_title"] is None
    assert "left out" in rows["130001"]["contact_title_note"]


@pytest.mark.parametrize(
    ("unit", "site", "owned"),
    [
        # The site of the city or county that a smaller body works for.
        (_district("240001", "ACTON HOUSING AUTHORITY", "50"), "actontx.gov", False),
        (_district("240001", "ACTON HOUSING AUTHORITY", "50"), "cityofacton-tx.gov", False),
        (_district("240001", "PARK COUNTY DRAINAGE BOARD", "51"), "co.park.tx.us", False),
        (_district("240001", "PARK COUNTY DRAINAGE BOARD", "51"), "parkcountytx.gov", False),
        (_district("240001", "SAN AGUSTIN DITCH", "64"), "actontx.gov", False),
        (_district("240001", "ACTON SOIL DISTRICT", "88"), "texas.gov", False),
        (_district("240001", "TIMBERS SOIL DISTRICT", "88"), "tsd.state.tx.gov", False),
        (_district("240001", "ACTON SOIL DISTRICT", "88"), "acton.k12.tx.us", False),
        (_district("240001", "ACTON FIRE DISTRICT", "24"), "actonfire.org/about/staff", False),
        # A site of its own.
        (_district("240001", "ACTON HOUSING AUTHORITY", "50"), "actonhousing.org", True),
        (_district("240001", "PARK COUNTY SOIL CONSERVATION DISTRICT", "88"), "parkscd.org", True),
        (_district("240001", "KALE LIBRARY DISTRICT", "52"), "kale.lib.tx.us", True),
        (_district("240001", "WEST ACTON METROPOLITAN DISTRICT", "99"), "wamd.org", True),
    ],
)
async def test_a_district_owns_only_a_site_that_names_it(settings, unit, site, owned) -> None:
    sheets = _sheets()
    sheets["General Purpose"] += [
        _row("140001", "CITY OF ACTON", CITY),
        _row("140002", "COUNTY OF PARK", COUNTY),
    ]
    sheets["Special District"] += [unit | {"WEB_ADDRESS": site}]
    result = await call_adapter(
        _adapter(settings, sheets), "units.search", {"unit_type": "special_district"}
    )
    row = next(r for r in result.data["units"] if r["census_government_id"] == "240001")
    assert (row["domain"] is not None) is owned
    assert row["website_note"] == (None if owned else "Not confirmed as this body's own site.")


@pytest.mark.parametrize(
    ("name", "kind", "site", "owned"),
    [
        ("TOWN OF DOVRE", TOWN, "co.barron.tx.us", False),
        ("TOWN OF BARRON", TOWN, "co.barron.tx.us", False),
        ("CITY OF KINGSTON", CITY, "bartowcounty.com", False),
        ("TOWN OF ACTON", TOWN, "cityofacton.org", False),
        ("CITY OF ACTON", CITY, "actontownship.org", True),
        ("CITY OF MILLEN", CITY, "millenchamber.com", False),
        ("CITY OF MILLEN", CITY, "texas.gov", False),
        ("TOWN OF MILLEN", TOWN, "millenlibrary.org", False),
        ("TOWN OF MILLEN", TOWN, "millenschool.org", False),
        ("TOWN OF MILLEN", TOWN, "millentwpfire.org", False),
        ("TOWN OF MILLEN", TOWN, "millenpolice.org", False),
        ("CITY OF FIRESTONE", CITY, "firestone.org", True),
        ("COUNTY OF MILLEN", COUNTY, "millenparishpolicejury.com", True),
        ("COUNTY OF MILLEN", COUNTY, "cityofmillen.org", False),
        ("CITY OF MILLEN", CITY, "millen.com/cityhall", True),
        ("CITY OF NEW ACTON", CITY, "na-tx.gov", True),
        ("CITY OF PHILBURG", CITY, "phil.gov", True),
        ("COUNTY OF GOLDSBORO", COUNTY, "goldsborocounty.org", True),
        ("COUNTY OF CHAMBERS", COUNTY, "co.chambers.tx.us", True),
        ("COUNTY OF JEFFERSON", COUNTY, "jeffcotx.us", True),
    ],
)
async def test_a_government_owns_only_a_site_that_names_it(
    settings, name, kind, site, owned
) -> None:
    unit = _row("140003", name, kind, WEB_ADDRESS=site)
    extra = [] if name == "CITY OF ACTON" else [_row("140001", "CITY OF ACTON", CITY)]
    row = (await _rows(settings, "General Purpose", unit, *extra))["140003"]
    assert (row["domain"] is not None) is owned
    assert row["website"].endswith(site)


async def test_pension_systems_and_schools_own_their_own_sites(settings) -> None:
    plan = {"UNIT_TYPE": "2 - MUNICIPAL"}
    shown = await _rows(
        settings,
        "Public Pension Sys",
        _row("510001", "AUSTIN RETIREMENT SYSTEM", PENSION, plan, WEB_ADDRESS="austin.gov/budget"),
        _row("510002", "AUSTIN FIRE PENSION FUND", PENSION, plan, WEB_ADDRESS="austintx.gov"),
        _row("510003", "ACTON PENSION FUND", PENSION, plan, WEB_ADDRESS="actonpension.org"),
    )
    assert [shown[f"51000{n}"]["domain"] for n in (1, 2, 3)] == [None, None, "actonpension.org"]
    shown = await _rows(
        settings,
        "School District",
        _row("310001", "EIGHT MILE SCH DIST 6", SCHOOL, WEB_ADDRESS="trenton.k12.tx.us"),
        _row("310002", "AUSTIN CITY SCH DIST", SCHOOL, WEB_ADDRESS="austintx.gov"),
    )
    assert shown["310001"]["domain"] == "trenton.k12.tx.us"
    assert shown["310002"]["domain"] is None


@pytest.mark.parametrize(
    "site",
    [
        "alpha.org.and.bravo.com",
        "alpha.org.also.www.bravo.org",
        "www.alpha.com.in.progress.of.setting.up",
        "alpha.org.or.gov",
        "http://isp.example.net/~mary/",
    ],
)
async def test_two_sites_and_personal_pages_are_not_a_website(settings, site) -> None:
    unit = _row("150001", "CITY OF ALPHA", CITY, WEB_ADDRESS=site)
    row = (await _rows(settings, "General Purpose", unit))["150001"]
    assert (row["website"], row["domain"]) == (None, None)
    assert row["website_note"]


@pytest.mark.parametrize("site", ["co.alpha.or.us", "alpha.k12.or.us", "www.alpha.net"])
async def test_state_and_school_hosts_are_still_read(settings, site) -> None:
    unit = _row("150001", "CITY OF ALPHA", CITY, WEB_ADDRESS=site)
    row = (await _rows(settings, "General Purpose", unit))["150001"]
    assert row["website"] == f"http://{site}"


NAMES = {
    "General Purpose": [
        _row("160001", "COUNTY OF KING", COUNTY, POPULATION="2,340,211"),
        _row("160002", "COUNTY OF KINGS", COUNTY, POPULATION="154,913"),
        _row("160003", "CITY OF COEUR D ALENE", CITY),
        _row("160004", "COUNTY OF LA PORTE", COUNTY),
        _row("160005", "COUNTY OF DUPAGE", COUNTY),
        _row("160006", "CITY OF O FALLON", CITY),
        _row("160007", "CITY OF NEW BOSTON", CITY, POPULATION="600,000"),
        _row("160008", "CITY OF BOSTON", CITY, POPULATION="500,000"),
        _row("160009", "METRO GOVERNMENT OF KENTON-MOORE COUNTY", CITY, POPULATION="700,000"),
        _row("160010", "CITY OF KENTON", CITY, POPULATION="900"),
        _row("160011", "COUNTY OF BIXBY-DAWES", CITY, POPULATION="150,000"),
        _row("160012", "UNIFIED GOVERNMENT OF DAWES COUNTY AND TULE CITY", CITY),
        _row("160013", "MUNICIPALITY OF DENVALE", CITY),
        _row("160014", "TOWN OF NEW YORK MILLS", CITY, FIPS_STATE="36"),
        _row("160015", "CITY OF NEW YORK", CITY, FIPS_STATE="36", POPULATION="8,478,072"),
    ],
    "Special District": [
        _district("260001", "RODEO FIRE PROT DIST", "24"),
        _district("260002", "HAYES CDD", "99"),
    ],
    "School District": [
        _row("360001", "BOSTON CITY SCH", SCHOOL, SCHOOL_ENROLLMENT="45,742"),
        _row("360002", "GWINNETT CO SCHS", SCHOOL, SCHOOL_ENROLLMENT="182,214"),
        _row("360003", "KALE UNIF SCH DIST", SCHOOL, SCHOOL_ENROLLMENT="9"),
        _row("360004", "PARSONS USD 503", SCHOOL, SCHOOL_ENROLLMENT="8"),
        _row("360005", "ST PAUL CITY BD OF EDUCATION", SCHOOL, SCHOOL_ENROLLMENT="18,284"),
        _row("360006", "ST PAUL CO SPECIAL SCH DT", SCHOOL, SCHOOL_ENROLLMENT="4,570"),
        _row("360007", "ST PAUL COMMUNITY COLLEGE", SCHOOL, SCHOOL_ENROLLMENT="24,562"),
        _row("360008", "EAST FELIX SCHOOL DISTRICT", SCHOOL, SCHOOL_ENROLLMENT="7")
        | {"FIPS_STATE": "22"},
    ],
    "Public Pension Sys": [
        _row("560001", "TX MUNICIPAL RETIREMENT SYSTEM", PENSION, UNIT_TYPE="0 - STATE"),
        _row("560002", "TEACHERS RETIREMENT SYSTEM (TRS)", PENSION, UNIT_TYPE="0 - STATE"),
        _row("560003", "CO PERA JUDICIAL DIVISION", PENSION, UNIT_TYPE="0 - STATE")
        | {"FIPS_STATE": "08"},
        _row("560004", "CALPERS JUDGES' FUND I", PENSION, UNIT_TYPE="0 - STATE")
        | {"FIPS_STATE": "06"},
        _row("560005", "PERSI BASE DB PLAN", PENSION, UNIT_TYPE="0 - STATE") | {"FIPS_STATE": "16"},
        _row("560006", "N Y C EMPLOYEES RETIREMENT SYSTEM", PENSION, UNIT_TYPE="2 - MUNICIPAL")
        | {"FIPS_STATE": "36"},
        _row("560007", "MOSERS STATE EMPLOYEES' PENSION PLAN", PENSION, UNIT_TYPE="0 - STATE")
        | {"FIPS_STATE": "29"},
        _row("560008", "KENTON TEACHERS PENSION FD", PENSION, UNIT_TYPE="2 - MUNICIPAL"),
        _row("560009", "OH SERS DEATH BENEFIT PLAN", PENSION, UNIT_TYPE="0 - STATE")
        | {"FIPS_STATE": "39"},
        _row("560011", "AVON CITY POLICE PENSION PLAN", PENSION, UNIT_TYPE="2 - MUNICIPAL"),
        _row("560012", "BIG AVON RET PLAN", PENSION, UNIT_TYPE="2 - MUNICIPAL"),
        _row("560013", "TX AVON RETIREMENT SYSTEM", PENSION, UNIT_TYPE="0 - STATE"),
        _row("560014", "TEXAS LAKE RETIREMENT SYSTEM", PENSION, UNIT_TYPE="0 - STATE"),
        _row("560015", "TX JUDGES LAKE RETIREMENT SYSTEM", PENSION, UNIT_TYPE="0 - STATE"),
        _row("560010", "PUBLIC SAFETY PERSONNEL SYSTEM", PENSION, UNIT_TYPE="0 - STATE")
        | {"FIPS_STATE": "04"},
    ],
}


@pytest.fixture
def names(settings):
    adapter = _adapter(
        settings, {sheet: NAMES.get(sheet, []) + _sheets()[sheet] for sheet in HEADERS}
    )

    async def search(**options):
        return await call_adapter(adapter, "units.search", options)

    return search


@pytest.mark.parametrize(
    ("query", "first"),
    [
        ("Boston Public Schools", "360001"),
        ("Gwinnett County Public Schools", "360002"),
        ("Kale Unified School District", "360003"),
        ("Parsons Unified School District", "360004"),
        ("Coeur d'Alene", "160003"),
        ("LaPorte County", "160004"),
        ("Du Page County", "160005"),
        ("O'Fallon", "160006"),
        ("Kings County", "160002"),
        ("King County", "160001"),
        ("Boston", "160008"),
        ("rodeo fire protection district", "260001"),
        ("Hayes community development district", "260002"),
        ("Texas Municipal Retirement System", "560001"),
        ("Texas teachers retirement", "560002"),
        ("Colorado PERA", "560003"),
        ("City of Kenton", "160009"),
        ("Kenton", "160009"),
        ("City of Bixby", "160011"),
        ("City of Tule City", "160012"),
        ("City of Denvale", "160013"),
        ("New York, NY", "160015"),
        ("New York, New York", "160015"),
        ("Gwinnett County Public School System", "360002"),
        ("Boston School District", "360001"),
        ("St. Paul Public Schools", "360005"),
        ("St Paul City School District", "360005"),
        ("East Felix Parish School System", "360008"),
        ("California Public Employees Retirement System", "560004"),
        ("Colorado Public Employees Retirement Association", "560003"),
        ("Public Employee Retirement System of Idaho", "560005"),
        ("New York City Employees Retirement System", "560006"),
        ("NYC Employees Retirement", "560006"),
        ("Missouri State Employees Retirement System", "560007"),
        ("Kenton Teachers Pension Fund", "560008"),
        ("Avon Retirement System", "560013"),
        ("Texas Lake Retirement System", "560014"),
        ("School Employees Retirement System of Ohio", "560009"),
    ],
)
async def test_the_name_people_type_finds_the_body_first(names, query, first) -> None:
    assert _ids(await names(query=query))[0] == first


async def test_added_words_do_not_reach_other_bodies(names) -> None:
    # A town is no city, the second name of a merged government is a county, a college is no
    # school system, and personnel is not PERS.
    assert "160014" not in _ids(await names(query="City of New York Mills"))
    assert _ids(await names(query="City of Dawes"))[0] != "160009"
    assert "360007" not in _ids(await names(query="St. Paul Public Schools"))
    assert _ids(await names(query="Arizona Public Employees Retirement")) == []


async def test_a_state_after_a_comma_is_a_filter(names) -> None:
    assert _ids(await names(query="Kenton, TX", state="TX")) == _ids(await names(query="Kenton"))
    assert (await names(query="Kenton, Ohio")).data["total"] == 0
    assert (await names(query="Kenton, TX", state="OH")).data["total"] == 0


async def test_a_state_code_in_a_plan_is_not_a_county(names) -> None:
    assert "560003" not in _ids(await names(query="county", limit=100))


async def test_a_chosen_sort_ignores_how_close_a_name_is(names) -> None:
    assert _ids(await names(query="Boston", sort="population"))[:2] == ["160007", "160008"]


async def test_equal_names_keep_one_order(settings) -> None:
    twins = [_district(unit_id, "UNION DITCH", "64") for unit_id in ("270010", "27009", "270002")]
    for rows in (twins, twins[::-1]):
        shown = await _rows(settings, "Special District", *rows, query="union ditch")
        assert list(shown) == ["27009", "270002", "270010"]


async def test_an_unknown_county_lists_the_names_in_the_file(settings) -> None:
    sheets = _sheets()
    sheets["General Purpose"] += [
        _row("170001", "CITY OF HARTFORD", CITY, FIPS_STATE="09", COUNTY_AREA_NAME="CAPITOL"),
        _row("170002", "CITY OF NEW YORK", CITY)
        | {"FIPS_STATE": "36", "COUNTY_AREA_NAME": "NEW YORK CITY"},
        _row("170003", "MUNICIPALITY OF ANCHORAGE", CITY)
        | {"FIPS_STATE": "02", "COUNTY_AREA_NAME": "ANCHORAGE MUNICIPALITY"},
        _row("170004", "CITY OF WASHINGTON DC", CITY)
        | {"FIPS_STATE": "11", "COUNTY_AREA_NAME": "WASHINGTON DC"},
    ]
    adapter = _adapter(settings, sheets)

    async def search(county: str, **options):
        return await call_adapter(adapter, "units.search", {"county": county} | options)

    note = (await search("Hartford", state="CT")).data["note"]
    assert "no county called Hartford in CT. It does have Capitol." in note
    assert "50 states" not in note
    for borough in ("Kings", "Brooklyn", "Manhattan"):
        assert "listed as New York City" in (await search(borough, state="NY")).data["note"]
    assert ", Travis, " in (await search("Traviss")).data["note"]
    assert _ids(await search("Anchorage", state="AK")) == ["170003"]
    assert _ids(await search("District of Columbia")) == ["170004"]


async def test_cities_that_do_the_work_of_a_county_are_announced(census) -> None:
    result = await census(unit_type="county", state="PA")
    assert result.data["total"] == 0
    assert "Use unit_type municipality to see 1 city or town in such" in result.data["note"]
    assert "municipality" not in (await census(unit_type="county", state="TX")).data["note"]


async def test_the_call_for_a_merged_county_finds_its_cities(settings) -> None:
    sheets = _sheets()
    duval = {"COUNTY_AREA_NAME": "DUVAL", "FIPS_STATE": "12"}
    sheets["General Purpose"] += [
        _row("171001", "CITY OF JACKSONVILLE", CITY, duval),
        _row("171002", "CITY OF ATLANTIC BEACH", CITY, duval),
    ]
    adapter = _adapter(settings, sheets)

    async def search(**options):
        return await call_adapter(adapter, "units.search", options)

    for query, count, place in (
        ({"query": "Philadelphia", "unit_type": "county"}, 1, "Philadelphia City and state PA"),
        ({"query": "Philadelphia County"}, 1, "Philadelphia City and state PA"),
        ({"query": "Duval County"}, 2, "Duval and state FL"),
    ):
        note = (await search(**query)).data["note"]
        assert (
            f"unit_type municipality, county {place}, and leave out query, to see {count}" in note
        )
        county, _, state = place.partition(" and state ")
        assert (await search(unit_type="municipality", county=county, state=state)).data[
            "total"
        ] == count


async def test_the_empty_note_fits_the_question(census) -> None:
    async def note(**options) -> str:
        return (await census(**options)).data["note"]

    assert "put the state in state" in await note(query="Springfield IL")
    assert "put the state in state" in await note(query="Springfield Illinois")
    assert "put the state in state" not in await note(query="Springfield", state="IL")
    # The hint stands beside rows too, because a state's plans hold its code.
    assert "put the state in state" in await note(query="Employees TX")
    assert "put the state in state" not in await note(query="Travis Co")
    assert "acronym" in await note(query="qqq")
    assert "name words" not in await note(state="WY")
    assert "departments of a city" in await note(state="WY")
    found = await note(query="Austin")
    assert "Names of people are left out" in found
    assert "active" not in found


async def test_two_dormant_bodies_are_counted(settings) -> None:
    sheets = _sheets()
    sheets["General Purpose"].append(_row("180001", "TOWN OF OLD", TOWN, ACTIVE="N"))
    result = await call_adapter(
        _adapter(settings, sheets), "units.search", {"unit_type": "township"}
    )
    assert "2 dormant left out" in result.data["note"]


async def test_every_state_code_is_read(settings) -> None:
    # Codes in the order of their numbers, with a dot where a number is not used.
    codes = (
        "AL AK . AZ AR CA . CO CT DE DC FL GA . HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT "
        "NE NV NH NJ NM NY NC ND OH OK OR PA . RI SC SD TN TX UT VT VA . WA WV WI WY"
    ).split()
    wanted = {number: code for number, code in enumerate(codes, 1) if code != "."}
    assert len(wanted) == 51
    # The workbook can hold these codes as numbers, which lose their leading zeros.
    rows = [
        _row(str(900000 + number), f"CITY OF N{number}", CITY, POPULATION="1")
        | {"FIPS_STATE": number, "FIPS_COUNTY": 7, "FIPS_PLACE": 500}
        for number in wanted
    ]
    adapter = _adapter(settings, _sheets() | {"General Purpose": rows})
    result = await call_adapter(
        adapter, "units.search", {"unit_type": "municipality", "limit": 100}
    )
    shown = {row["census_government_id"]: row for row in result.data["units"]}
    assert len(shown) == 51
    for number, code in wanted.items():
        row = shown[str(900000 + number)]
        assert row["state"] == code
        assert row["county_fips"] == f"{number:02}007"
        assert row["place_fips"] == f"{number:02}00500"


# Each function code in the 2026 file with the words a search uses for it.
FUNCTION_CODES = {
    "01": "airport",
    "02": "cemetery",
    "03": "commercial",
    "04": "corrections",
    "05": "corrections",
    "09": "education",
    "24": "fire",
    "32": "health",
    "40": "hospital",
    "41": "industrial_development",
    "42": "mortgage_credit",
    "44": "highway",
    "45": "highway",
    "50": "housing",
    "51": "drainage",
    "52": "library",
    "59": "natural_resources",
    "60": "parking",
    "61": "parks",
    "62": "police",
    "63": "flood_control",
    "64": "irrigation",
    "77": "welfare",
    "79": "welfare",
    "80": "sewer",
    "81": "solid_waste",
    "86": "reclamation",
    "87": "port",
    "88": "soil_conservation",
    "89": "other_single_function",
    "91": "water",
    "92": "electric_power",
    "93": "natural_gas",
    "94": "transit",
    "96": "fire water",
    "97": "natural_resources water",
    "98": "sewer water",
    "99": "multi_function",
}


async def test_every_function_finds_its_codes(settings) -> None:
    rows = [_district(f"2900{code}", f"DISTRICT {code}", code) for code in FUNCTION_CODES]
    adapter = _adapter(settings, _sheets() | {"Special District": rows})
    for function in {word for words in FUNCTION_CODES.values() for word in words.split()}:
        result = await call_adapter(adapter, "units.search", {"function": function})
        wanted = {
            f"2900{code}" for code, words in FUNCTION_CODES.items() if function in words.split()
        }
        assert set(_ids(result)) == wanted, function


REGISTRY = f"""{DOTGOV_HEADER}
phila.gov,City,Office of Innovation and Technology,,Philadelphia,PA,a@example.org
newphiladelphiaoh.gov,City,City of new philadelphia,,New Philadelphia,OH,a@example.org
philadelphiacountyms.gov,County,Philadelphia County,,Philadelphia,MS,a@example.org
nyc.gov,City,The NYC Office of Technology and Innovation,,Brooklyn,NY,a@example.org
norwichnewyork.gov,City,City of Norwich New York,,Norwich,NY,a@example.org
austinfire.gov,City,City of Austin Fire,,Pflugerville,TX,a@example.org
austintexas.gov,City,City of Austin,,Austin,TX,a@example.org
texas.gov,State or territory,State of Texas,,Austin,TX,a@example.org
"""


@pytest.mark.parametrize(
    ("query", "domains"),
    [
        ("City of Philadelphia", ["phila.gov", "newphiladelphiaoh.gov"]),
        (
            "Philadelphia",
            ["phila.gov", "newphiladelphiaoh.gov", "philadelphiacountyms.gov"],
        ),
        ("Philadelphia County", ["philadelphiacountyms.gov"]),
        ("New York City", ["nyc.gov", "norwichnewyork.gov"]),
        ("City of Austin", ["austintexas.gov", "austinfire.gov"]),
        ("Austin", ["austintexas.gov", "austinfire.gov"]),
        ("https://www.austintexas.gov/", ["austintexas.gov"]),
        ("www.austintexas.gov", ["austintexas.gov"]),
        ("austintexas.gov", ["austintexas.gov"]),
        ("https://www.nobody.gov/austin", []),
    ],
)
async def test_the_closest_domain_comes_first(settings, query, domains) -> None:
    adapter = _adapters(settings, Upstream(dotgov=REGISTRY))[1]
    result = await call_adapter(adapter, "domains.search", {"query": query})
    assert _domains(result) == domains


async def test_a_name_search_says_that_some_entries_name_an_office(dotgov) -> None:
    warning = "Some entries name an office"
    assert warning in (await dotgov(query="Austin")).data["note"]
    assert warning not in (await dotgov(query="Austin", city="Austin")).data["note"]
    assert warning not in (await dotgov(query="gsa.gov")).data["note"]
    assert warning not in (await dotgov(state="TX")).data["note"]
