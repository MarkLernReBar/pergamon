from __future__ import annotations

import csv
import io
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.job_titles import build_adapters

MATCH, GET, TECH = "titles.match", "occupations.get", "technology.occupations"
CHIEFS, MARKETING, SALES = "11-1011.00", "11-2021.00", "11-2022.00"
ADS, REPS, DEVELOPERS = "11-2011.00", "41-3091.00", "15-1252.00"
MINERS, HYDRO, GENERAL = "47-5041.00", "11-3051.06", "11-1021.00"
SECRETARIES, OTHER, INDUSTRIAL = "43-6011.00", "13-1199.00", "11-3051.00"
CARPENTERS, CABINETS, TRAFFIC = "47-2031.00", "51-7011.00", "53-2021.00"
TACTICAL, PAINT, LEGAL = "55-2013.00", "19-4042.00", "43-6012.00"
LAWYERS, EYES = "23-1011.00", "29-2099.05"
NAMES = {
    CHIEFS: "Chief Executives",
    GENERAL: "General and Operations Managers",
    ADS: "Advertising and Promotions Managers",
    MARKETING: "Marketing Managers",
    SALES: "Sales Managers",
    INDUSTRIAL: "Industrial Production Managers",
    HYDRO: "Hydroelectric Production Managers",
    OTHER: "Business Operations Specialists, All Other",
    DEVELOPERS: "Software Developers",
    "15-1299.08": "Computer Systems Engineers/Architects",
    "17-2051.00": "Civil Engineers",
    "27-2012.00": "Producers and Directors",
    REPS: "Sales Representatives of Services",
    SECRETARIES: "Executive Secretaries and Executive Administrative Assistants",
    MINERS: "Continuous Mining Machine Operators",
    CARPENTERS: "Carpenters",
    CABINETS: "Cabinetmakers and Bench Carpenters",
    TRAFFIC: "Air Traffic Controllers",
    TACTICAL: "First-Line Supervisors of Tactical Operations Specialists",
    PAINT: "Environmental Science Technicians",
    LEGAL: "Legal Secretaries and Administrative Assistants",
    LAWYERS: "Lawyers",
    EYES: "Ophthalmic Medical Technologists",
    "27-2012.04": "Talent Directors",
}
TITLES: list[tuple[str, str, str, str]] = [
    (CHIEFS, "CEO (Chief Executive Officer)", "CEO", "02,08"),
    (CHIEFS, "Finance Vice President (Finance VP)", "Finance VP", "02"),
    (GENERAL, "Operations Manager", "", "02,04,10"),
    (GENERAL, "Revenue Director", "", "04,07"),
    (ADS, "Account Executive", "", "02"),
    (MARKETING, "Marketing Director", "", "02,04"),
    (MARKETING, "Product Manager", "", "10"),
    (MARKETING, "Account Manager", "", "08,09"),
    (SALES, "Sales VP (Sales Vice President)", "Sales VP", "02,09,10"),
    (SALES, "Sales Director", "", "02"),
    (SALES, "Account Manager", "", "10"),
    (HYDRO, "Demand Generation Manager", "", "10"),
    (DEVELOPERS, "Software Engineer", "", "02,99"),
    (DEVELOPERS, "Front End Developer", "", "10"),
    ("15-1299.08", "Machine Learning Engineer", "", "10"),
    ("15-1299.08", "Engineer", "", "02"),
    ("17-2051.00", "Engineer", "", "02"),
    ("17-2051.00", "Singer (Burning)", "", "04"),
    ("27-2012.00", "Director", "", "02"),
    (REPS, "Sales Account Executive", "", "10"),
    (REPS, "Sales Development Representative", "", "10"),
    (SECRETARIES, "Executive Assistant", "", "02"),
    (MINERS, "Continuous Miner Operator (CMO)", "CMO", "02"),
    (HYDRO, "Plant Account Executive", "", "10"),
    (MINERS, "Kiln Operator", "", "10"),
    (INDUSTRIAL, "Field Kiln Operator", "", "10"),
    (SECRETARIES, "Route Planner", "", "10"),
    (MINERS, "Planner, Route", "", "02"),
    *((code, f"Kiln Consultant {code}", "", "10") for code in list(NAMES)[:12]),
    (CABINETS, "Carpenter", "", "10"),
    (TACTICAL, "Intelligence Manager", "", "02"),
    (PAINT, "Lead-Based Paint Technician (Lead-Based Paint Tech)", "Lead-Based Paint Tech", "02"),
    (LEGAL, "Legal Secretary", "", "02"),
    (LAWYERS, "Counselor at Law", "", "04"),
    (LAWYERS, "Traffic (Court) Counselor", "", "04"),
    (OTHER, "Counselor", "", "10"),
    (OTHER, "Traffic Counselor", "", "10"),
    (EYES, "Certified Diagnostic Ophthalmic Sonographer (CDOS)", "CDOS", "02"),
    (CHIEFS, "Chief Diversity Officer (CDO)", "CDO", "02"),
    (SALES, "Business Development Director", "", "02"),
    (MARKETING, "Business Development Director", "", "02"),
    (MINERS, "Paint Tester", "", "10"),
    (INDUSTRIAL, "Kiln Operations Planner", "", "10"),
    (MINERS, "Glass Kiln Operator", "", "10"),
    (INDUSTRIAL, "Glass Kiln Night Shift Tester", "", "10"),
    *((code, "Operator", "", "10") for code in list(NAMES)[:11]),
    *((code, f"Loom Quality Assurance {code}", "", "10") for code in list(NAMES)[:12]),
    # Enough titles with the same words for a slip in them to be read.
    *((DEVELOPERS, f"Software Engineer Type{number}", "", "10") for number in range(25)),
]
COMMON = [
    (GENERAL, "Operations Manager", "Y"),
    (SALES, "Sales VP (Sales Vice President)", "N"),
    ("17-2051.00", "Engineer", "Y"),
    (MINERS, "Planner, Route", "Y"),
]
CRM = ("2.E.6.c", "Customer relationship management CRM software")
SOFTWARE: list[tuple[str, ...]] = [
    (SALES, "Atlas Zeta", "2.E.1", "Office suite software", "N", "N"),
    (SALES, "Salesforce software", *CRM, "Y", "Y"),
    (SALES, "Salesforce Visualforce", *CRM, "Y", "N"),
    (MARKETING, "Salesforce software", *CRM, "Y", "N"),
    (REPS, "Sales force automation software", *CRM, "N", "N"),
    (DEVELOPERS, "C", "2.E.3", "Development environment software", "N", "N"),
    (DEVELOPERS, "C++", "2.E.3", "Development environment software", "Y", "Y"),
    (DEVELOPERS, "WhatsApp", "2.E.7", "Messaging software", "N", "N"),
    (DEVELOPERS, "SAP software", "2.E.8", "Enterprise resource planning software", "Y", "N"),
    (CHIEFS, "Microsoft Power BI", "2.E.9", "Analytical software", "Y", "N"),
    (CHIEFS, "Ledgerly", "2.E.2", "Accounting software", "N", "N"),
    (GENERAL, "Option C Planner", "2.E.1", "Office suite software", "N", "N"),
    (GENERAL, "Clocky", "2.E.2.e", "Time accounting software", "N", "N"),
    (GENERAL, "Clocky Payroll", "2.E.2.e", "Time accounting software", "N", "N"),
    (CHIEFS, "Mailbird", "2.E.4", "Electronic mail software", "N", "N"),
    (REPS, "Mailbird", "2.E.4", "Electronic mail software", "N", "N"),
    (REPS, "Mailbird Pro", "2.E.4", "Electronic mail software", "N", "N"),
]
TABLES: dict[str, tuple[list[str], list[tuple[str, ...]]]] = {
    "occupation_data": (
        ["O*NET-SOC Code", "Title", "Description"],
        [(code, name, f"Work of {name}, and more.") for code, name in NAMES.items()],
    ),
    "job_titles": (
        ["O*NET-SOC Code", "Title", "Job Title", "Short Title", "Source(s)"],
        [(code, NAMES[code], title, short, source) for code, title, short, source in TITLES],
    ),
    "sample_of_reported_titles": (
        ["O*NET-SOC Code", "Title", "Reported Job Title", "Shown in My Next Move"],
        [(code, NAMES[code], title, shown) for code, title, shown in COMMON],
    ),
    "software_skills": (
        "O*NET-SOC Code,Title,Workplace Example,Element ID,Element Name,Hot Technology,"
        "In Demand".split(","),
        [(code, NAMES[code], *rest) for code, *rest in SOFTWARE],
    ),
    "task_statements": (
        "O*NET-SOC Code,Title,Task ID,Task,Task Type,Incumbents Responding,Date,"
        "Domain Source".split(","),
        [
            (SALES, "Sales Managers", "14", "Set quotas.", "Core", "21", "08/2025", "Expert"),
            (SALES, "Sales Managers", "15", "Resolve complaints.", "", "", "08/2025", "Analyst"),
            (MARKETING, "Marketing Managers", "16", "Plan ads.", "Core", "9", "08/2026", "Expert"),
        ],
    ),
    "job_zones": (
        ["O*NET-SOC Code", "Title", "Job Zone", "Date", "Domain Source"],
        [
            (CHIEFS, "Chief Executives", "5", "08/2023", "Analyst"),
            (SALES, "Sales Managers", "4", "08/2025", "Analyst"),
        ],
    ),
    "job_zone_reference": (
        "Job Zone,Name,Experience,Education,Job Training,Examples,SVP Range".split(","),
        [
            ("4", "Zone Four", "Some years", "Bachelor", "On the job", "Agents", "7 to 8"),
            ("5", "Zone Five", "Many years", "Graduate", "Little", "Surgeons", "8 up"),
        ],
    ),
}


def _csv(name: str) -> bytes:
    header, rows = TABLES[name]
    out = io.StringIO()
    csv.writer(out).writerows([header, *rows])
    return out.getvalue().encode()


class Site:
    def __init__(self) -> None:
        self.page = (
            '<a href="/dl_files/database/db_9_3_csv/occupation_data.csv">old</a>'
            '<a href="/dl_files/database/db_40_2_csv/occupation_data.csv">new</a>'
        )
        self.files = {name: _csv(name) for name in TABLES}
        self.status = 200
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.onetcenter.org" and not request.url.query
        path = request.url.path
        self.paths.append(path)
        if self.status != 200:
            return httpx.Response(self.status)
        if path == "/database.html":
            return httpx.Response(200, text=self.page)
        folder, _, name = path.rpartition("/")
        assert folder == "/dl_files/database/db_40_2_csv"
        dates = {"last-modified": "Tue, 15 Dec 2026 05:15:03 GMT"}
        return httpx.Response(200, content=self.files[name.removesuffix(".csv")], headers=dates)


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


async def _ask(site: Site, settings: Settings, capability: str, **options: Any) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


async def _title(settings: Settings, title: str, limit: int = 20) -> dict[str, Any]:
    result = await _ask(Site(), settings, MATCH, titles=[title], limit=limit)
    return dict(result.data["titles"][0])


def _found(row: dict[str, Any]) -> list[tuple[str, str]]:
    return [(c["onet_code"], c["matched_on"]) for c in row["candidates"]]


async def test_full_answer_requests_and_credit(settings: Settings) -> None:
    site = Site()
    result = await _ask(site, settings, MATCH, titles=["VP Sales", "zzqx"])
    folder = "/dl_files/database/db_40_2_csv"
    assert site.paths[0] == "/database.html"
    assert sorted(site.paths[1:]) == [
        f"{folder}/job_titles.csv",
        f"{folder}/occupation_data.csv",
        f"{folder}/sample_of_reported_titles.csv",
    ]
    data = result.data
    assert data["titles"][0] == {
        "title": "VP Sales",
        "status": "matched",
        "read_as": None,
        "read_from_typed_title": {
            "seniority": "vp",
            "seniority_words": "vice president",
            "functions": ["Sales"],
        },
        "candidates": [
            {
                "onet_code": SALES,
                "soc_code": "11-2022",
                "occupation": "Sales Managers",
                "job_family": "Management",
                "function": "Sales",
                "matched_on": "same_words",
                "matched_title": "Sales VP (Sales Vice President)",
                "common_title": True,
                "title_sources": [
                    "Workers and occupational experts",
                    "User input",
                    "Employer job postings",
                ],
                "url": "https://www.onetonline.org/link/summary/11-2022.00",
            }
        ],
        "candidates_total": 1,
        "note": None,
    }
    assert (data["count"], data["titles_by_status"]) == (2, {"matched": 1, "no_match": 1})
    assert data["database_release"] == "O*NET 40.2" and data["database_posted"] == "2026-12-15"
    assert "read from the title as typed, not from the O*NET database" in data["note"]
    assert "Pergamon grouping" in data["note"] and "ESCO" in data["note"]
    assert "O*NET 40.2 Database" in result.attribution
    assert "has not approved, endorsed, or tested" in result.attribution
    assert result.source_urls[0] == "https://www.onetcenter.org/database.html"
    assert len(result.source_urls) == 4
    (item,) = result.primitives
    assert (item.kind, item.id) == ("entity", "occupation-titles:occupation:11-2022.00")
    assert item.identifiers == {"onet_soc_code": SALES, "soc_code": "11-2022"}


@pytest.mark.parametrize(
    ("title", "status", "found"),
    [
        ("sales manager", "matched", [(SALES, "occupation_title")]),
        ("SALES MANAGERS", "matched", [(SALES, "occupation_title")]),
        ("Vice-President of Sales", "matched", [(SALES, "same_words")]),
        ("Sales V.P.", "matched", [(SALES, "job_title")]),
        ("VP Sales at Acme Robotics", "matched", [(SALES, "same_words")]),
        ("Sales Director @Acme", "matched", [(SALES, "job_title")]),
        ("Sales Director (Remote)", "matched", [(SALES, "job_title")]),
        ("Frontend Developer", "matched", [(DEVELOPERS, "job_title")]),
        ("Front-end Developer", "matched", [(DEVELOPERS, "job_title")]),
        ("Sr. Software Engineer II", "matched", [(DEVELOPERS, "level_words_aside")]),
        ("Staff Software Engineer", "matched", [(DEVELOPERS, "level_words_aside")]),
        ("Head of Marketing", "close", [(MARKETING, "read_as_manager")]),
        ("Chief Marketing Officer", "close", [(MARKETING, "read_as_manager")]),
        ("SVP Marketing", "close", [(MARKETING, "read_as_manager")]),
        ("President, Founder / CEO", "close", [(CHIEFS, "part_of_typed_title")]),
        ("Executive Assistant to the CEO", "matched", [(SECRETARIES, "job_title")]),
        ("Machine Learning", "close", [("15-1299.08", "longer_title")]),
        ("Night Field Kiln Operator", "close", [(INDUSTRIAL, "part_of_typed_title")]),
        ("Global Sales Manager", "close", [(SALES, "part_of_typed_title")]),
        ("Burning", "close", [("17-2051.00", "longer_title")]),
        # Both parts are shown, and the one that fits the function words comes first.
        (
            "Global Product Sales Manager",
            "ambiguous",
            [(SALES, "part_of_typed_title"), (MARKETING, "part_of_typed_title")],
        ),
        ("Software Eng\u00edneer", "matched", [(DEVELOPERS, "job_title")]),
    ],
)
async def test_titles_people_type(
    settings: Settings, title: str, status: str, found: list[tuple[str, str]]
) -> None:
    row = await _title(settings, title)
    assert (row["status"], _found(row)) == (status, found)


@pytest.mark.parametrize(
    ("title", "how"),
    [
        ("Senior Marketing Manager", "level_words_aside"),
        ("Marketing Manager II", "level_words_aside"),
        ("Manager, Marketing", "same_words"),
        ("Marketing Manager EMEA", "part_of_typed_title"),
        ("Head of Marketing", "read_as_manager"),
    ],
)
async def test_an_occupation_name_is_found_in_other_wordings(
    settings: Settings, title: str, how: str
) -> None:
    # No listed title of this occupation says Marketing Manager.
    row = await _title(settings, title)
    assert _found(row) == [(MARKETING, how)]
    assert row["candidates"][0]["matched_title"] == "Marketing Managers"


async def test_the_occupation_name_comes_first(settings: Settings) -> None:
    row = await _title(settings, "Lead Carpenter")
    assert [code for code, _ in _found(row)] == [CARPENTERS, CABINETS]
    assert row["status"] == "matched" and "Other occupations list this title" in row["note"]
    data = (await _ask(Site(), settings, GET, occupation="Senior Carpenter")).data
    assert data["occupation"]["onet_code"] == CARPENTERS
    assert data["occupation"]["titles"] == [] and "no titles" in data["note"]


async def test_every_function_that_lists_the_title_is_shown(settings: Settings) -> None:
    row = await _title(settings, "Vice President, Business Development")
    assert row["status"] == "ambiguous" and "fits 2 occupations" in row["note"]
    assert [code for code, _ in _found(row)] == [SALES, MARKETING]


async def test_lead_the_metal_is_not_a_leader(settings: Settings) -> None:
    assert (await _title(settings, "Tech Lead"))["status"] == "no_match"
    row = await _title(settings, "Lead Paint Technician")
    assert _found(row) == [(PAINT, "longer_title")]
    assert row["read_from_typed_title"]["seniority"] is None
    assert _found(await _title(settings, "Lead Paint Tester"))[0][1] == "part_of_typed_title"


async def test_loose_matches_do_not_open_an_occupation(settings: Settings) -> None:
    row = await _title(settings, "Business Intelligence Manager")
    assert _found(row) == [(TACTICAL, "part_of_typed_title")] and row["status"] == "ambiguous"
    assert "reads as Data and analytics" in row["note"]
    for title, code in (("Naval Intelligence Manager", TACTICAL), ("Burning", "17-2051.00")):
        assert (await _title(settings, title))["status"] == "close"
        data = (await _ask(Site(), settings, GET, occupation=title)).data
        assert data["occupation"] is None and "one onet_code" in data["note"]
        assert [choice["onet_code"] for choice in data["choices"]] == [code]


async def test_an_exact_name_is_clear_whatever_its_words_say(settings: Settings) -> None:
    row = await _title(settings, "Talent Director")
    assert row["read_from_typed_title"]["functions"] == ["Human resources"]
    assert (row["status"], row["note"]) == ("matched", None)
    assert _found(row) == [("27-2012.04", "occupation_title")]
    for title, code in (("Air Traffic Controller", TRAFFIC), ("Legal Secretary", LEGAL)):
        row = await _title(settings, title)
        assert (row["status"], row["note"], _found(row)[0][0]) == ("matched", None, code)
    data = (await _ask(Site(), settings, GET, occupation="Air Traffic Controller")).data
    assert data["occupation"]["onet_code"] == TRAFFIC


async def test_the_exact_title_is_tried_before_the_clean_one(settings: Settings) -> None:
    row = await _title(settings, "Counselor at Law")
    assert _found(row) == [(LAWYERS, "job_title")] and row["read_as"] is None
    assert _found(await _title(settings, "Counselor at Acme")) == [(OTHER, "job_title")]
    row = await _title(settings, "Traffic (Court) Counselor")
    assert sorted(_found(row)) == [(OTHER, "job_title"), (LAWYERS, "job_title")]
    assert _found(await _title(settings, "Director (Sales)")) == [(SALES, "same_words")]


async def test_short_forms_that_end_in_s_are_not_plurals(settings: Settings) -> None:
    assert _found(await _title(settings, "CDO")) == [(CHIEFS, "job_title")]
    assert _found(await _title(settings, "CDOS")) == [(EYES, "job_title")]


@pytest.mark.parametrize(
    "title",
    [
        "Executive Assistant, CEO",
        "Executive Assistant - CEO",
        "Executive Assistant/CEO",
        "Exec. Asst. to CFO",
        "Senior Executive Assistant, Office of the CFO",
    ],
)
async def test_the_boss_of_an_assistant_is_left_out(settings: Settings, title: str) -> None:
    row = await _title(settings, title)
    assert row["status"] == "matched" and _found(row)[0][0] == SECRETARIES
    read = row["read_from_typed_title"]
    assert (read["seniority"], read["functions"]) == (None, [])
    # A department is not a boss.
    row = await _title(settings, "Executive Assistant, Marketing")
    assert row["read_from_typed_title"]["functions"] == ["Marketing"]


async def test_double_titles_and_order_of_loose_matches(settings: Settings) -> None:
    # Operator alone could be any of 11 occupations.
    assert (await _title(settings, "Owner/Operator"))["status"] == "no_match"
    # Director names no kind of work, so only the other half counts.
    for title in ("Director/Carpenter", "Director + Carpenter"):
        row = await _title(settings, title)
        assert sorted(code for code, _ in _found(row)) == [CARPENTERS, CABINETS]
    # Three words narrow a title, however many occupations have them.
    row = await _title(settings, "Loom Quality Assurance")
    assert (row["status"], row["candidates_total"]) == ("ambiguous", 12)
    # Operations is work in every department.
    row = await _title(settings, "Kiln Operations Planner")
    assert (row["status"], row["note"]) == ("matched", None)
    # The shorter of two longer titles is nearer, though its code is higher.
    row = await _title(settings, "Glass Kiln")
    assert _found(row) == [(MINERS, "longer_title"), (INDUSTRIAL, "longer_title")]
    # The part that holds more of the typed words is nearer.
    row = await _title(settings, "Night Glass Kiln Operator")
    assert row["candidates"][0]["words_not_matched"] == ["night"]


async def test_a_title_with_several_occupations_lists_them(settings: Settings) -> None:
    row = await _title(settings, "Engineer")
    assert row["status"] == "ambiguous" and "fits 2 occupations" in row["note"]
    # The one workers often report comes first.
    assert _found(row) == [("17-2051.00", "job_title"), ("15-1299.08", "job_title")]
    row = await _title(settings, "Engineer", limit=1)
    assert (len(row["candidates"]), row["candidates_total"]) == (1, 2)
    row = await _title(settings, "Route Planner")
    assert _found(row) == [(MINERS, "same_words"), (SECRETARIES, "job_title")]
    # Sales words in the title put the sales occupation first.
    row = await _title(settings, "Account Manager")
    assert [code for code, _ in _found(row)] == [SALES, MARKETING]


async def test_a_listing_in_another_function_is_flagged(settings: Settings) -> None:
    row = await _title(settings, "Demand Gen Manager")
    assert row["status"] == "ambiguous" and _found(row) == [(HYDRO, "job_title")]
    assert "reads as Marketing" in row["note"] and "in Production" in row["note"]
    row = await _title(settings, "Account Executive")
    assert _found(row) == [(ADS, "job_title"), (REPS, "longer_title")]
    assert "reads as Sales" in row["note"]
    row = await _title(settings, "Machine Learning Engineer")
    assert row["status"] == "matched"


async def test_short_forms_with_two_meanings(settings: Settings) -> None:
    row = await _title(settings, "CMO")
    assert row["read_as"] == "chief marketing officer" and row["status"] == "ambiguous"
    assert _found(row) == [(MARKETING, "read_as_manager"), (MINERS, "other_short_form")]
    assert "short form for another job" in row["note"]
    row = await _title(settings, "SDR")
    assert _found(row) == [(REPS, "job_title")] and row["status"] == "matched"
    assert "Write it out" in (await _title(settings, "CPO"))["note"]


async def test_part_of_a_title_names_the_words_left_out(settings: Settings) -> None:
    row = await _title(settings, "Revenue Operations Manager EMEA Partners")
    assert _found(row) == [(GENERAL, "part_of_typed_title")]
    assert row["candidates"][0]["matched_title"] == "Operations Manager"
    assert row["candidates"][0]["words_not_matched"] == ["revenue", "emea", "partners"]
    assert "Only part" in row["note"]


async def test_a_slip_in_spelling_is_read_and_said(settings: Settings) -> None:
    row = await _title(settings, "Sofware Enginer")
    assert row["read_as"] == "software engineer" and "spelling was read as" in row["note"]
    assert row["status"] == "matched"
    # Few titles have the word Burning, so a near word is not forced into it.
    assert (await _title(settings, "Burming"))["status"] == "no_match"


@pytest.mark.parametrize(
    ("title", "words"),
    [
        ("Manager", "names a rank and no kind of work"),
        ("Co-Founder", "names a rank and no kind of work"),
        ("Business Owner", "names a rank and no kind of work"),
        ("Growth Marketer", "No title in the database fits"),
        # Partner is a rank, but a partner manager has a job.
        ("Partner Manager", "No title in the database fits"),
        ("Gesch\u00e4ftsf\u00fchrer", "not in English"),
        ("Consultant", "12 occupations have longer titles"),
        ("Senior Consultant", "12 occupations have longer titles"),
        ("QA", "12 occupations have longer titles"),
        ("!!!", "no words"),
        ("12", "no words"),
    ],
)
async def test_no_match_is_never_forced(settings: Settings, title: str, words: str) -> None:
    row = await _title(settings, title)
    assert (row["status"], row["candidates"], row["candidates_total"]) == ("no_match", [], 0)
    assert words in row["note"]


async def test_a_bare_rank_is_not_a_clear_match(settings: Settings) -> None:
    row = await _title(settings, "Director")
    assert row["status"] == "ambiguous" and "may not be the one meant" in row["note"]
    assert (await _title(settings, "CEO"))["status"] == "matched"


@pytest.mark.parametrize(
    ("title", "seniority", "functions"),
    [
        ("Chief Financial Officer", "c_level", ["Finance"]),
        ("CRO", "c_level", ["Sales"]),
        ("President", "c_level", []),
        ("Founder & CEO", "owner", []),
        ("SVP, Sales & Marketing", "vp", ["Sales", "Marketing"]),
        ("Head of People", "head", ["Human resources"]),
        ("Senior Director of IT", "director", ["Software and IT"]),
        ("Sr Mgr Procurement", "manager", ["Procurement"]),
        ("Lead Engineer", "lead", ["Engineering"]),
        ("Lead Generation Specialist", None, ["Marketing"]),
        ("Senior Accountant", "senior", ["Finance"]),
        ("Marketing Intern", "entry", ["Marketing"]),
        ("Product Owner", None, []),
        ("Assistant to the Vice President", None, []),
        ("Secretary to the President", None, []),
        ("VP Assistant", None, []),
        ("Salesforce Specialist", None, []),
        ("Internal Revenue Agent", None, []),
        ("RevOps", None, ["Sales", "Operations"]),
        ("Data Scientist", None, ["Data and analytics"]),
        ("General Counsel", None, ["Legal and compliance"]),
        ("Customer Support Rep", None, ["Customer service"]),
        ("Warehouse Lead", "lead", ["Supply chain"]),
        ("CIO", "c_level", ["Software and IT"]),
        ("Public Information Officer", None, ["Marketing"]),
        ("Real Estate Developer", None, []),
        ("Curriculum Developer", None, []),
        ("Business Developer", None, ["Sales"]),
        ("Document Controller", None, []),
        ("Pest Controller", None, []),
        ("Financial Controller", None, ["Finance"]),
        ("Talent Agent", None, []),
        ("Talent Acquisition Manager", "manager", ["Human resources"]),
        ("Night Auditor", None, []),
        ("Data Warehouse Engineer", None, ["Data and analytics", "Engineering"]),
        ("Marketing Professor", None, []),
    ],
)
async def test_words_read_from_the_typed_title(
    settings: Settings, title: str, seniority: str | None, functions: list[str]
) -> None:
    read = (await _title(settings, title))["read_from_typed_title"]
    assert (read["seniority"], read["functions"]) == (seniority, functions)


async def test_occupation_with_every_list(settings: Settings) -> None:
    site = Site()
    result = await _ask(site, settings, GET, occupation="11-2022.00")
    row = result.data["occupation"]
    assert row["description"] == "Work of Sales Managers, and more."
    assert row["job_zone"] == {
        "job_zone": 4,
        "name": "Zone Four",
        "experience": "Some years",
        "education": "Bachelor",
        "job_training": "On the job",
        "examples": "Agents",
        "svp_range": "7 to 8",
        "date": "08/2025",
        "source": "Analyst",
    }
    assert row["titles"][0] == {
        "title": "Sales VP (Sales Vice President)",
        "short_title": "Sales VP",
        "common_title": True,
        "shown_in_my_next_move": False,
        "sources": [
            "Workers and occupational experts",
            "User input",
            "Employer job postings",
        ],
    }
    assert row["tasks"] == [
        {
            "task_id": "14",
            "task": "Set quotas.",
            "task_type": "Core",
            "workers_answering": 21,
            "date": "08/2025",
            "source": "Expert",
        },
        {
            "task_id": "15",
            "task": "Resolve complaints.",
            "task_type": None,
            "workers_answering": None,
            "date": "08/2025",
            "source": "Analyst",
        },
    ]
    assert [(s["name"], s["in_demand"]) for s in row["software"]] == [
        ("Salesforce software", True),
        ("Salesforce Visualforce", False),
        ("Atlas Zeta", False),
    ]
    assert result.data["list_totals"] == {"titles": 7, "tasks": 2, "software": 3}
    assert result.page.next_cursor is None and len(result.source_urls) == 8
    assert "does not say how many use it" in result.data["note"]
    assert "no other equipment" in result.data["note"]
    assert result.primitives[0].summary == row["description"]


async def test_occupation_lists_page_and_can_be_left_out(settings: Settings) -> None:
    site = Site()
    result = await _ask(site, settings, GET, occupation="112022", limit=1, include=["titles"])
    assert set(result.data["list_totals"]) == {"titles"} and result.page.next_cursor == "1"
    assert "Some lists are longer" in result.data["note"]
    assert not any("task" in path or "software" in path for path in site.paths)
    result = await _ask(Site(), settings, GET, occupation="11-2022", limit=1, offset=1)
    assert result.data["occupation"]["tasks"][0]["task_id"] == "15"
    result = await _ask(Site(), settings, GET, occupation="11-2022", offset=9)
    assert "offset is past the end" in result.data["note"]


async def test_occupation_by_title_choices_and_gaps(settings: Settings) -> None:
    data = (await _ask(Site(), settings, GET, occupation="Head of Marketing")).data
    assert data["occupation"]["onet_code"] == MARKETING
    assert "matched to this occupation by its title" in data["note"]
    data = (await _ask(Site(), settings, GET, occupation="Account Manager")).data
    assert data["occupation"] is None and "one onet_code" in data["note"]
    assert [c["onet_code"] for c in data["choices"]] == [SALES, MARKETING]
    data = (await _ask(Site(), settings, GET, occupation="11-3051")).data
    assert data["occupation"]["onet_code"] == INDUSTRIAL
    assert "Hydroelectric Production Managers (11-3051.06)" in data["note"]
    data = (await _ask(Site(), settings, GET, occupation="15-1299")).data
    assert data["occupation"] is None and data["choices"][0]["onet_code"] == "15-1299.08"
    data = (await _ask(Site(), settings, GET, occupation="15-1132")).data
    assert (data["occupation"], data["choices"]) == (None, [])
    assert "older code may have changed" in data["note"]
    data = (await _ask(Site(), settings, GET, occupation="13-1199.00")).data
    assert "no tasks or software or job_zone" in data["note"]
    assert data["occupation"]["job_zone"] is None


@pytest.mark.parametrize(
    ("typed", "code"),
    [
        ("SOC 11-2022", SALES),
        ("O*NET 11-2022.00", SALES),
        ("11-2022.0", SALES),
        ("11-2022.00 Sales Managers", SALES),
        ("11202200", SALES),
    ],
)
async def test_codes_with_a_label(settings: Settings, typed: str, code: str) -> None:
    data = (await _ask(Site(), settings, GET, occupation=typed, limit=1)).data
    assert data["occupation"]["onet_code"] == code


@pytest.mark.parametrize(
    ("options", "codes"),
    [
        ({"product": "Salesforce"}, [SALES, MARKETING]),
        ({"product": "sales force"}, [SALES, MARKETING, REPS]),
        ({"product": "SAP"}, [DEVELOPERS]),
        ({"product": "PowerBI"}, [CHIEFS]),
        ({"product": "MS Power BI"}, [CHIEFS]),
        ({"product": "c++"}, [DEVELOPERS]),
        ({"product": "Salesforce", "function": "Marketing"}, [MARKETING]),
        ({"product": "Salesforce", "in_demand": True}, [SALES]),
        ({"category": "CRM"}, [SALES, MARKETING, REPS]),
        ({"category": "accounting"}, [CHIEFS]),
        ({"category": "time accounting software"}, [GENERAL]),
        ({"product": "Salesforce", "category": "CRM"}, [SALES, MARKETING]),
        ({"product": "Salesforce", "offset": 1}, [MARKETING]),
        ({"category": "e-mail"}, [REPS, CHIEFS]),
        # Two matching products put an occupation before one with a lower code.
        ({"product": "Mailbird"}, [REPS, CHIEFS]),
    ],
)
async def test_occupations_that_use_a_product(
    settings: Settings, options: dict[str, Any], codes: list[str]
) -> None:
    data = (await _ask(Site(), settings, TECH, **options)).data
    assert [row["onet_code"] for row in data["occupations"]] == codes


async def test_product_rows_counts_and_page(settings: Settings) -> None:
    result = await _ask(Site(), settings, TECH, product="Salesforce", limit=1)
    data = result.data
    assert data["occupations"][0]["products"][0] == {
        "name": "Salesforce software",
        "category": "Customer relationship management CRM software",
        "category_id": "2.E.6.c",
        "hot_technology": True,
        "in_demand": True,
    }
    assert data["occupations"][0]["in_demand"] is True
    assert (data["count"], data["total"]) == (1, 2)
    assert data["occupations_by_function"] == {"Sales": 1, "Marketing": 1}
    assert data["products_matched"] == {"Salesforce software": 2, "Salesforce Visualforce": 1}
    assert (result.page.total, result.page.next_cursor) == (2, "1")
    result = await _ask(Site(), settings, TECH, product="Salesforce", limit=1, offset=1)
    assert [row["onet_code"] for row in result.data["occupations"]] == [MARKETING]
    assert result.page.next_cursor is None
    for options in ({"function": "Marketing"}, {"function": "Marketing", "in_demand": False}):
        data = (await _ask(Site(), settings, TECH, product="Salesforce", **options)).data
        assert data["products_matched"] == {"Salesforce software": 1}
    data = (await _ask(Site(), settings, TECH, product="Mailbird", in_demand=True)).data
    assert (data["total"], data["products_matched"]) == (0, {})
    data = (await _ask(Site(), settings, TECH, product="C")).data
    assert data["products_matched"] == {"C": 1}
    data = (await _ask(Site(), settings, TECH, category="CRM")).data
    assert data["categories_matched"] == ["Customer relationship management CRM software"]


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"product": "Gongly"}, "does not mean that nobody uses it"),
        ({"product": "salesforse"}, "number of occupations, are Salesforce software (2)."),
        ({"product": "Mailbird Online"}, "number of occupations, are Mailbird (2)."),
        ({"product": "Power 365"}, "number of occupations, are Microsoft Power BI (1)."),
        (
            {"category": "payroll"},
            "Set product instead for listed products such as Clocky Payroll.",
        ),
        ({"category": "acounting"}, "Similar kinds are Accounting software."),
        ({"product": "CRM"}, "set category, such as Customer relationship"),
        ({"category": "basketry"}, "No kind of software in the database is named basketry"),
        ({"product": "SAP", "category": "CRM"}, "not in that category"),
        ({"product": "SAP", "function": "Sales"}, "1 occupations use it, but none fit"),
        ({"product": "SAP", "offset": 5}, "offset is past the last of 1"),
        ({"product": "!!"}, "names no product !!"),
    ],
)
async def test_empty_software_answers_say_why(
    settings: Settings, options: dict[str, Any], words: str
) -> None:
    data = (await _ask(Site(), settings, TECH, **options)).data
    assert data["occupations"] == [] and words in data["note"]


async def test_an_unknown_category_lists_the_real_ones(settings: Settings) -> None:
    data = (await _ask(Site(), settings, TECH, category="basketry")).data
    assert "Electronic mail software" in data["categories_available"]
    assert "categories_available lists them all" in data["note"]
    data = (await _ask(Site(), settings, TECH, category="CRM")).data
    assert "categories_available" not in data


async def test_only_fifty_products_are_named(settings: Settings) -> None:
    site = Site()
    for number in range(60):
        row = f"{SALES},Sales Managers,Widget {number},2.E.1,Office suite software,N,N\n"
        site.files["software_skills"] += row.encode()
    data = (await _ask(site, settings, TECH, product="Widget")).data
    assert len(data["products_matched"]) == 50
    assert "products_matched shows the 50 most listed of 60 products." in data["note"]


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (MATCH, {"titles": []}),
        (MATCH, {"titles": ["x"] * 101}),
        (MATCH, {"titles": [" "]}),
        (MATCH, {"titles": ["x" * 201]}),
        (MATCH, {"titles": ["Buyer"], "limit": 51}),
        (GET, {"occupation": "11-2022", "limit": 1001}),
        (GET, {"occupation": "11-2022", "offset": 10_001}),
        (GET, {"occupation": "11-2022", "include": ["wages"]}),
        (TECH, {}),
        (TECH, {"product": "Excel", "limit": 501}),
        (TECH, {"product": "Excel", "function": "Wizardry"}),
    ],
)
async def test_invalid_options(settings: Settings, capability: str, options: Any) -> None:
    with pytest.raises(ValidationError):
        await _ask(Site(), settings, capability, **options)


async def test_one_title_may_be_plain_text(settings: Settings) -> None:
    result = await _ask(Site(), settings, MATCH, titles="Sales Director")
    assert result.data["count"] == 1


async def test_publisher_trouble_is_an_error(settings: Settings) -> None:
    site = Site()
    site.status = 500
    with pytest.raises(UpstreamError):
        await _ask(site, settings, MATCH, titles=["Buyer"])
    site = Site()
    site.page = "<html>moved</html>"
    with pytest.raises(UpstreamError, match="no longer links"):
        await _ask(site, settings, MATCH, titles=["Buyer"])
    site = Site()
    site.files["job_titles"] = b"Code,Name\n1,2\n"
    with pytest.raises(UpstreamError, match="expected columns"):
        await _ask(site, settings, MATCH, titles=["Buyer"])
    site = Site()
    site.files["job_titles"] += b"11-9999.00,None,Ghost\n"
    with pytest.raises(UpstreamError, match="broken row"):
        await _ask(site, settings, MATCH, titles=["Buyer"])
    site = Site()
    site.files["job_titles"] += b"11-9999.00,None,Ghost,,02\n"
    with pytest.raises(UpstreamError, match="not listed"):
        await _ask(site, settings, MATCH, titles=["Buyer"])


async def test_files_are_kept_for_a_day(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site()
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    await call_adapter(adapter, MATCH, {"titles": ["Buyer"]})
    await call_adapter(adapter, MATCH, {"titles": ["Sales Director"]})
    assert len(site.paths) == 4
    later = SimpleNamespace(monotonic=lambda: time.monotonic() + 86_401)
    monkeypatch.setattr("pergamon.providers.bulk_files.time", later)
    await call_adapter(adapter, MATCH, {"titles": ["Buyer"]})
    await http.close()
    assert len(site.paths) == 8


def test_descriptor_states_the_license_and_credit(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    described = adapter.descriptor
    assert "Creative Commons Attribution 4.0 International License" in str(described.license)
    assert "by the U.S. Department of Labor, Employment and Training" in str(described.attribution)
    assert adapter.primitive_capabilities() == {c.id for c in described.capabilities}


async def test_a_file_without_values_is_an_error(settings: Settings) -> None:
    site = Site()
    header, *rows = site.files["software_skills"].decode().splitlines()
    site.files["software_skills"] = "\n".join(
        [header, *(",".join("" for _ in header.split(",")) for _ in rows)]
    ).encode()
    with pytest.raises(UpstreamError, match="no values in"):
        await _ask(site, settings, "technology.occupations", product="Salesforce")
    site = Site()
    site.files["software_skills"] = site.files["software_skills"].replace(b".00,", b",")
    with pytest.raises(UpstreamError, match="no readable occupation codes"):
        await _ask(site, settings, "technology.occupations", product="Salesforce")


async def test_a_product_the_file_does_not_name_stays_empty(settings: Settings) -> None:
    result = await _ask(Site(), settings, "technology.occupations", product="Zorbforce")
    assert result.data["total"] == 0 and "names no product" in result.data["note"]
