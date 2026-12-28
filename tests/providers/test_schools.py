from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import schools
from pergamon.providers.schools import build_adapters

DISTRICTS, DISTRICT, SCHOOLS, COLLEGES = (
    "districts.search",
    "districts.get",
    "schools.search",
    "colleges.search",
)
Row = dict[str, Any]

YEARS = {
    schools.DISTRICTS: "1986&ndash;2024",
    schools.FINANCE: "1991, 1994&ndash;2020",
    schools.POVERTY: "1995, 1997, 1999&ndash;2024",
    schools.SCHOOLS: "1986&ndash;2025",
    schools.INTERNET: "2020&ndash;2021",
    schools.SUPPORT: "2011, 2013, 2015, 2017, 2020, 2021",
    schools.COLLEGES: "1980, 1984&ndash;2025",
    schools.TUITION: "1986&ndash;2023",
    schools.RATIO: "2009&ndash;2024",
    schools.FALL: "1986&ndash;2024",
    schools.COLLEGE_FINANCE: "1979, 1983&ndash;2023",
    schools.PROGRAMS: "1983&ndash;2023",
}


def district(leaid: str, name: str, enrollment: int | None, **more: Any) -> Row:
    return {
        "leaid": leaid,
        "lea_name": name,
        "fips": int(leaid[:2]),
        "enrollment": enrollment,
        "phone": "5555550100",
        "street_location": "1 Main St",
        "city_location": "Springfield",
        "state_location": "OH",
        "zip_location": "43001",
        "street_mailing": "1 Main St",
        "city_mailing": "Springfield",
        "state_mailing": "OH",
        "zip_mailing": "43001",
        "county_name": "Clark County",
        "county_code": f"{int(leaid[:2])}023",
        "agency_type": 1,
        "boundary_change_indicator": 1,
        "lowest_grade_offered": -1,
        "highest_grade_offered": 12,
        "teachers_total_fte": 100.0,
        "staff_total_fte": 250.5,
        "number_of_schools": 4,
        "spec_ed_students": -1,
        "migrant_students": -2,
        "english_language_learners": -3,
        "cbsa": "-2",
        **more,
    }


def school(ncessch: str, name: str, enrollment: int | None, **more: Any) -> Row:
    return {
        "ncessch": ncessch,
        "school_name": name,
        "leaid": ncessch[:7],
        "lea_name": "Springfield City",
        "fips": int(ncessch[:2]),
        "enrollment": enrollment,
        "phone": "(555)555-0111",
        "street_location": "2 Oak Ave",
        "city_location": "SPRINGFIELD",
        "state_location": "OH",
        "zip_location": "43001",
        "school_level": 3,
        "school_type": 1,
        "school_status": 1,
        "charter": 0,
        "lowest_grade_offered": 9,
        "highest_grade_offered": 12,
        "teachers_fte": 50.0,
        "free_or_reduced_price_lunch": -1,
        "direct_certification": -1,
        "county_code": None,
        "latitude": None,
        **more,
    }


def college(unitid: int, name: str, size: int, **more: Any) -> Row:
    return {
        "unitid": unitid,
        "inst_name": name,
        "inst_alias": "-2",
        "inst_size": size,
        "fips": 39,
        "address": "3 College Rd",
        "city": "Springfield",
        "state_abbr": "OH",
        "zip": "43001-1234",
        "county_name": "Clark County",
        "county_fips": 39023,
        "phone_number": "5555550122",
        "url_school": "www.example.org/",
        "url_application": "apply.example.org",
        "chief_admin_name": "Pat Example",
        "chief_admin_title": "President",
        "ein": "001234567",
        "sector": 1,
        "inst_control": 1,
        "institution_level": 4,
        "currently_active_ipeds": 1,
        "hbcu": 0,
        "cbsa": -2,
        **more,
    }


def finance(leaid: str, **more: Any) -> Row:
    return {
        "leaid": leaid,
        "fips": int(leaid[:2]),
        "enrollment_fall_responsible": 1000,
        "exp_current_elsec_total": 15_000_400,
        "exp_total": 20_000_000,
        "exp_current_student_transport": 700_000,
        "exp_tech_supplies_services": 0,
        "exp_tech_equipment": -2,
        "outlay_capital_construction": 900_000,
        "debt_longterm_outstand_end_fy": 5_000_000,
        "rev_total": 21_000_000,
        "rev_fed_state_title_i": 300_000,
        **more,
    }


def poverty(leaid: str, share: float) -> Row:
    return {
        "leaid": leaid.lstrip("0"),
        "fips": str(int(leaid[:2])),
        "est_population_5_17_poverty_pct": share,
        "est_population_5_17": 2000.0,
        "est_population_5_17_poverty": 2000.0 * share,
        "est_population_total": 9000.0,
    }


def tables() -> dict[str, list[Row]]:
    """Made-up rows in the shape of the source."""
    a = [
        district("3900001", "Springfield City", 5000),
        district("3900002", "North Clark Local", 900, county_name="Greene County"),
        district("3900003", "Clark Academy Charter", 300, agency_type=7),
        district("3900004", "Old Springfield", None, boundary_change_indicator=2),
        district("3900005", "St. Mary's ISD", -1, highest_grade_offered=8, zip_location="44002"),
        district("3900006", "", 77),
        district("0600007", "Mount De Kalb Unified", 4000, state_location="CA"),
    ]
    s25 = [
        school("390000100001", "Springfield High", 1200, free_or_reduced_price_lunch=300),
        school(
            "390000100002",
            "Lincoln Elementary",
            400,
            school_level=1,
            lowest_grade_offered=-1,
            highest_grade_offered=5,
            free_or_reduced_price_lunch=360,
        ),
        school(
            "390000100003",
            "Closed High",
            500,
            school_status=2,
            free_or_reduced_price_lunch=500,
        ),
        school(
            "390000300004",
            "Clark Charter H S",
            300,
            charter=1,
            lea_name="Clark Academy Charter",
            direct_certification=120,
            city_location="Dayton",
        ),
        school("390000100005", "Trade Center", None, school_type=3, school_level=-2),
    ]
    s24 = [{**row, "county_code": "39023", "latitude": 39.9} for row in s25[:4]]
    unit = {"unitid": 100001}
    return {
        schools.DISTRICTS.format(year=2024): a,
        schools.DISTRICTS.format(year=2023): [
            district("3900001", "Springfield City", 5100),
            district("3900004", "Old Springfield", 800),
        ],
        schools.DISTRICTS.format(year=2022): [district("3900001", "Springfield City", 5200)],
        schools.DISTRICTS.format(year=2021): [
            district("3900001", "Springfield City", 5000, english_language_learners=600),
            district("3900002", "North Clark Local", 900, english_language_learners=20),
        ],
        schools.PROGRAMS.format(year=2023): [
            {
                "unitid": unit,
                "fips": 39,
                "cipcode_6digit": code,
                "award_level": level,
                "race": 99,
                "sex": 99,
                "awards_6digit": awards,
            }
            for unit, code, level, awards in (
                (100001, 480508, 4, 5),
                (100001, 480508, 31, 2),
                (100001, 150614, 4, 1),
                (100002, 480508, 4, 30),
                (100001, 490102, 7, 9),
            )
        ],
        schools.FINANCE.format(year=2020): [
            finance("3900001"),
            finance("3900002", exp_current_student_transport=950_000, exp_total=2_000_000),
            finance("3900003", exp_current_student_transport=0, enrollment_fall_responsible=0),
        ],
        schools.POVERTY.format(year=2024): [
            poverty("3900001", 0.27047),
            poverty("3900002", 0.081),
            poverty("0600007", 0.4),
        ],
        schools.SCHOOLS.format(year=2025): s25,
        schools.SCHOOLS.format(year=2024): s24,
        schools.INTERNET.format(year=2021): [
            {
                "ncessch": "390000100001",
                "leaid": "3900001",
                "fips": 39,
                "sch_internet_fiber": 1,
                "sch_internet_wifi": 0,
                "sch_internet_wifiendev": 900,
            },
            {
                "ncessch": "390000100002",
                "leaid": "3900001",
                "fips": 39,
                "sch_internet_fiber": 1,
                "sch_internet_wifi": -1,
                "sch_internet_wifiendev": -3,
            },
        ],
        schools.SUPPORT.format(year=2021): [
            {"ncessch": "390000100001", "leaid": "3900001", "fips": 39, "nurses_fte": "1.500"},
            {"ncessch": "390000100002", "leaid": "3900001", "fips": 39, "nurses_fte": "-1.000"},
        ],
        schools.COLLEGES.format(year=2025): [
            college(100001, "Springfield State University", 5, inst_alias="SSU | Clark State"),
            college(
                100002,
                "Clark Beauty School",
                1,
                institution_level=1,
                inst_control=3,
                sector=9,
                chief_admin_title="Owner/Director",
                phone_number="55555501330042",
            ),
            college(100003, "Closed College", 2, currently_active_ipeds=0),
            college(100004, "Example A & M College", 2, hbcu=1, inst_control=2, fips=48),
        ],
        schools.TUITION.format(year=2023): [
            {
                **unit,
                "fips": 39,
                "level_of_study": level,
                "tuition_type": kind,
                "tuition_fees_published": price,
                "tuition_fees_ft": price,
                "tuition_ft": price - 500,
                "fees_ft": 500,
                "credit_hour_charge_pt": -2,
            }
            for level, kind, price in ((1, 2, 9000), (1, 3, 9000), (1, 4, 20_000), (2, 3, 11_000))
        ],
        schools.RATIO.format(year=2024): [{**unit, "fips": 39, "student_faculty_ratio": 17}],
        schools.FALL.format(year=2024, level_of_study=99): [
            {**unit, "fips": 39, "race": 99, "sex": 99, "ftpt": kind, "enrollment_fall": heads}
            for kind, heads in ((99, 21_000), (1, 15_000), (2, 6000))
        ],
        schools.COLLEGE_FINANCE.format(year=2023): [
            {**unit, "fips": 39, "rev_total_current": 5_000_000, "exp_total_current": -2}
        ],
    }


class Site:
    """The API: exact filters, pages, and lists of IDs only for number columns."""

    def __init__(self, page: int = 10_000) -> None:
        self.tables = tables()
        self.page = page
        self.asked: list[httpx.Request] = []
        self.broken: dict[str, int] = {}
        self.count_off = 0

    def paths(self) -> list[str]:
        return [request.url.path.removeprefix("/api/v1/") for request in self.asked]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked.append(request)
        path = request.url.path.removeprefix("/api/v1/")
        for part, status in self.broken.items():
            if part in path:
                return httpx.Response(status, json={"detail": "down"})
        if path == "api-endpoints/":
            rows: list[Row] = [
                {"endpoint_url": f"/api/v1/{file}", "years_available": years}
                for file, years in YEARS.items()
            ]
            return self.reply(rows)
        if path == "api-changes/":
            return self.reply(
                [{"order": 9, "version": "0.9.0"}, {"order": 10, "version": "0.10.0"}]
            )
        rows = self.tables.get(path, [])
        for name, value in request.url.params.items():
            if name != "page":
                listed = ("unitid", "fips", "cipcode_6digit")
                wanted = value.split(",") if name in listed else [value]
                rows = [row for row in rows if str(row.get(name)) in wanted]
        return self.reply(rows, int(request.url.params.get("page", 1)))

    def reply(self, rows: list[Row], page: int = 1) -> httpx.Response:
        size = self.page if "years_available" not in str(rows[:1]) else len(rows)
        start = (page - 1) * size
        return httpx.Response(
            200,
            json={"count": len(rows) + self.count_off, "results": rows[start : start + size]},
        )


async def ask(settings: Settings, capability: str, site: Site | None = None, **options: Any) -> Any:
    transport = httpx.MockTransport(site or Site())
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


def names(result: Any) -> list[str]:
    key = next(k for k in ("districts", "schools", "colleges") if k in result.data)
    return [row["name"] for row in result.data[key]]


def codes(value: Any) -> list[Any]:
    """Every missing code left anywhere in an answer."""
    if isinstance(value, dict):
        return [found for one in value.values() for found in codes(one)]
    if isinstance(value, list):
        return [found for one in value for found in codes(one)]
    return [value] if str(value) in ("-1", "-2", "-3", "-1.0", "-2.0", "-3.0") else []


# Districts


async def test_districts_of_a_state(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="Ohio")
    assert names(result) == [
        "Springfield City",
        "North Clark Local",
        "Clark Academy Charter",
        "St. Mary's ISD",
    ]
    first = result.data["districts"][0]
    assert first["school_year"] == "2024-25"
    assert first["phone"] == "(555) 555-0100"
    assert first["address"] == "1 Main St, Springfield, OH 43001"
    assert "mailing_address" not in first
    assert first["grades"] == "PK to 12"
    assert first["students"] == 5000
    assert first["students_per_teacher"] == 50.0
    assert first["county_fips"] == "39023"
    assert first["staff"] == {"teachers": 100, "all_staff": 250.5}
    assert first["child_poverty"]["percent_in_poverty"] == 27.0
    assert first["child_poverty"]["year"] == 2024
    assert "students" not in result.data["districts"][3]
    assert not codes(result.data)
    assert "from 2024-25" in result.data["note"]
    assert "private schools are missing" in result.data["note"]
    assert result.cache_ttl_seconds == 21_600


async def test_every_group_in_a_primitive(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", limit=1)
    (one,) = result.primitives
    assert one.id == "us-schools:districts:3900001"
    assert one.title == "Springfield City"
    assert one.identifiers == {"nces_district_id": "3900001"}
    assert one.summary == (
        "Regular local school district. 5,000 students. 1 Main St, Springfield, OH 43001. "
        "(555) 555-0100"
    )
    assert one.url.endswith("school-districts/ccd/directory/2024/?leaid=3900001")
    assert result.page.next_cursor == "1"
    assert result.page.total == 4
    assert f"{schools._API}school-districts/ccd/directory/2024/?fips=39" in result.source_urls


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"city": "springfield, OH", "zip": "440"}, ["St. Mary's ISD"]),
        ({"state": "OH", "county": "greene"}, ["North Clark Local"]),
        ({"state": "OH", "county": "Greene County"}, ["North Clark Local"]),
        ({"county": "39023", "state": "OH", "min_students": 4000}, ["Springfield City"]),
        ({"county": "6023"}, ["Mount De Kalb Unified"]),
        ({"state": "OH", "max_students": 900}, ["North Clark Local", "Clark Academy Charter"]),
        ({"state": "OH", "district_type": "charter"}, ["Clark Academy Charter"]),
        (
            {"state": "OH", "grade": "12"},
            ["Springfield City", "North Clark Local", "Clark Academy Charter"],
        ),
        ({"state": "OH", "min_child_poverty_percent": 20}, ["Springfield City"]),
        ({"state": "OH", "name": "Saint Marys School District"}, ["St. Mary's ISD"]),
        ({"name": "Mt DeKalb"}, ["Mount De Kalb Unified"]),
        ({"name": "clark"}, ["North Clark Local", "Clark Academy Charter"]),
        ({"state": "OH", "name": "Old Springfield"}, []),
        (
            {"state": "OH", "name": "Old Springfield", "include_closed": True},
            ["Old Springfield"],
        ),
    ],
)
async def test_district_filters(
    settings: Settings, options: dict[str, Any], expected: list[str]
) -> None:
    assert names(await ask(settings, DISTRICTS, **options)) == expected


async def test_a_misspelled_name_finds_the_nearest(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, name="Sprngfield City")
    assert names(result) == ["Springfield City"]
    assert "nearest spelling is SPRINGFIELD" in result.data["note"]


async def test_part_of_a_name_says_so(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, name="Springfield Wxyz")
    assert names(result) == ["Springfield City"]
    assert "only some of its words" in result.data["note"]
    nothing = await ask(settings, DISTRICTS, name="Wxyzz Academy")
    assert nothing.data["total"] == 0
    assert "No district fits" in nothing.data["note"]
    assert "No name here holds Wxyzz Academy" in nothing.data["note"]


async def test_the_same_name_comes_before_a_larger_one(settings: Settings) -> None:
    site = Site()
    path = schools.DISTRICTS.format(year=2024)
    site.tables[path] += [
        district("3900010", "Greater Lima Valley", 9000),
        district("3900011", "Lima City", 700),
    ]
    assert names(await ask(settings, DISTRICTS, site, name="Lima")) == [
        "Lima City",
        "Greater Lima Valley",
    ]


async def test_sort_by_money(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", sort_by="transportation_spending")
    assert names(result)[:2] == ["North Clark Local", "Springfield City"]
    paid = result.data["districts"][0]["finance"]
    assert paid["school_year"] == "2020-21"
    assert paid["transportation_spending"] == 950_000
    assert paid["spending_per_student"] == 15_000
    assert paid["zero_or_not_reported"] == ["technology_spending"]
    assert "technology_spending" not in paid
    assert "technology_equipment_spending" not in paid
    note = result.data["note"]
    assert "2 of 4 districts report zero or nothing for transportation_spending" in note
    assert "Money is from 2020-21" in note


async def test_sort_by_spending_per_student_and_poverty(settings: Settings) -> None:
    site = Site()
    site.tables[schools.FINANCE.format(year=2020)][1]["enrollment_fall_responsible"] = 500
    result = await ask(settings, DISTRICTS, site, state="OH", sort_by="spending_per_student")
    assert names(result)[:2] == ["North Clark Local", "Springfield City"]
    result = await ask(settings, DISTRICTS, sort_by="child_poverty")
    assert names(result)[:3] == ["Mount De Kalb Unified", "Springfield City", "North Clark Local"]
    assert "2 of 5 have no poverty estimate" in result.data["note"]


async def test_poverty_filter_counts_the_districts_without_a_figure(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", min_child_poverty_percent=5)
    assert names(result) == ["Springfield City", "North Clark Local"]
    assert "2 districts without a poverty estimate were left out" in result.data["note"]


async def test_reads_every_page(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schools, "_PAGE_ROWS", 3)
    site = Site(page=3)
    result = await ask(settings, DISTRICTS, site, limit=100)
    assert result.data["total"] == 5
    pages = [r.url.params.get("page") for r in site.asked if "ccd/directory" in r.url.path]
    assert sorted(pages, key=str) == ["2", "3", None]


async def test_a_short_answer_is_an_error(settings: Settings) -> None:
    site = Site()
    site.count_off = 1
    with pytest.raises(UpstreamError, match="counts 7 rows and sent 6"):
        await ask(settings, DISTRICTS, site, state="OH")


async def test_paging(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", limit=2, offset=2)
    assert names(result) == ["Clark Academy Charter", "St. Mary's ISD"]
    assert result.page.next_cursor is None
    past = await ask(settings, DISTRICTS, state="OH", offset=50)
    assert past.data["districts"] == []
    assert "offset is past the last of 4 matches" in past.data["note"]


async def test_an_unknown_county_names_near_ones(settings: Settings) -> None:
    with pytest.raises(InvalidOptions, match="Try Clark County, ") as error:
        await ask(settings, DISTRICTS, state="OH", county="Clarke County")
    assert "planning region" not in str(error.value)


async def test_an_unknown_city_uses_the_nearest(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", city="Sprinfield")
    assert result.data["total"] == 4
    assert "No city is spelled Sprinfield" in result.data["note"]


async def test_poverty_may_fail(settings: Settings) -> None:
    site = Site()
    site.broken = {"saipe": 400}
    result = await ask(settings, DISTRICTS, site, state="OH")
    assert result.data["total"] == 4
    assert "file with child poverty did not answer" in result.data["note"]
    assert result.cache_ttl_seconds == 0
    assert "Census" not in result.attribution
    with pytest.raises(UpstreamError):
        await ask(settings, DISTRICTS, site, state="OH", sort_by="child_poverty")


async def test_a_district_without_one_of_its_files_is_incomplete(settings: Settings) -> None:
    site = Site()
    site.broken = {"internet-access": 403}
    result = await ask(settings, "districts.get", site, district_id="3900001")
    assert result.data["district"]["name"] and "technology" not in result.data["district"]
    assert "internet and devices did not answer" in result.data["note"] and result.partial


async def test_the_directory_may_not_fail(settings: Settings) -> None:
    site = Site()
    site.broken = {"ccd/directory": 400}
    with pytest.raises(UpstreamError):
        await ask(settings, DISTRICTS, site, state="OH")


async def test_a_slow_file_gives_a_clear_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(schools, "_MAIN_SECONDS", 0.05)
    site = Site()

    async def slow(request: httpx.Request) -> httpx.Response:
        if "directory" in request.url.path:
            await asyncio.sleep(0.5)
        return site(request)

    http = HttpGateway(settings, transport=httpx.MockTransport(slow), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    with pytest.raises(UpstreamError, match="more than a minute"):
        await call_adapter(adapter, DISTRICTS, {"state": "OH"})
    await http.close()


async def test_credit_names_the_newest_version_and_today(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH")
    today = datetime.now(UTC)
    assert result.attribution == (
        "US Department of Education Common Core of Data, US Census Bureau Small Area Income and "
        "Poverty Estimates, Education Data Portal (Version 0.10.0), Urban Institute, accessed "
        f"{today:%B} {today.day}, {today.year}, https://educationdata.urban.org/documentation/, "
        "made available under the ODC Attribution License."
    )


async def test_no_cookie_is_sent(settings: Settings) -> None:
    site = Site()

    def with_cookie(request: httpx.Request) -> httpx.Response:
        reply = site(request)
        reply.headers["set-cookie"] = "made=up; Path=/"
        return reply

    http = HttpGateway(settings, transport=httpx.MockTransport(with_cookie), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    await call_adapter(adapter, DISTRICTS, {"state": "OH"})
    await http.close()
    assert not any(request.headers.get("cookie") for request in site.asked)


DISTRICT_FILE = schools.DISTRICTS.format(year=2024)
SCHOOL_FILE = schools.SCHOOLS.format(year=2025)


@pytest.mark.parametrize(
    ("typed", "first", "second"),
    [
        ("Lima City", "Lima City Public Schools", "Lima County Public Schools"),
        ("Lima City Schools", "Lima City Public Schools", "Lima County Public Schools"),
        ("Lima County", "Lima County Public Schools", "Lima City Public Schools"),
        ("Lima Co", "Lima County Public Schools", "Lima City Public Schools"),
    ],
)
@pytest.mark.parametrize("heads", [(100, 900), (900, 100)])
async def test_a_city_is_not_a_county(
    settings: Settings, typed: str, first: str, second: str, heads: tuple[int, int]
) -> None:
    site = Site()
    both = ("Lima City Public Schools", "Lima County Public Schools")
    for number, (name, students) in enumerate(zip(both, heads, strict=True)):
        leaid = f"390001{number}"
        site.tables[DISTRICT_FILE].append(district(leaid, name, students))
        site.tables[SCHOOL_FILE].append(school(f"{leaid}00001", name, 500, lea_name=name))
    assert names(await ask(settings, DISTRICTS, site, state="OH", name=typed)) == [first, second]
    assert names(await ask(settings, SCHOOLS, site, state="OH", district=typed)) == [first]


async def test_a_number_behind_the_name_does_not_matter(settings: Settings) -> None:
    site = Site()
    site.tables[DISTRICT_FILE] += [
        district("3900010", "NORTH LIMA CITY 74", 9000),
        district("3900011", "LIMA CITY 33", 700),
        district("3900012", "LIMA CITY 40", 800),
    ]
    found = await ask(settings, DISTRICTS, site, name="Lima City Public Schools")
    assert names(found) == ["LIMA CITY 40", "LIMA CITY 33", "NORTH LIMA CITY 74"]
    assert names(await ask(settings, DISTRICTS, site, name="Lima City 33")) == ["LIMA CITY 33"]


@pytest.mark.parametrize("typed", ["LAUSD", "HISD", "CFISD", "FBISD", "SCUCISD", "FCPS"])
async def test_a_short_name_never_becomes_another_district(settings: Settings, typed: str) -> None:
    site = Site()
    others = ("Las Lomitas", "Lamar CISD", "Santa Fe ISD", "Santa Ana SCUSD", "OCPS Hall")
    for number, name in enumerate(others):
        leaid = f"390001{number}"
        site.tables[DISTRICT_FILE].append(district(leaid, name, 900))
        site.tables[SCHOOL_FILE].append(school(f"{leaid}00001", name, 500, lea_name=name))
    result = await ask(settings, DISTRICTS, site, state="OH", name=typed)
    assert names(result) == []
    assert "Try the full name" in result.data["note"]
    result = await ask(settings, SCHOOLS, site, state="OH", district=typed)
    assert names(result) == []
    assert "Try the full name" in result.data["note"]


async def test_misspelled_common_words(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, name="Sprngfield Independant Shool Distrct")
    assert names(result) == ["Springfield City"]
    spelled = "nearest spelling is SPRINGFIELD INDEPENDENT SCHOOL DISTRICT"
    assert spelled in result.data["note"]


async def test_new_york_city_money_is_under_one_id(settings: Settings) -> None:
    site = Site()
    site.tables[DISTRICT_FILE] += [
        district("3600077", "NEW YORK CITY GEOGRAPHIC DISTRICT # 2", 55_000, agency_type=2),
        district("3600114", "NEW YORK CITY EXAMPLE CHARTER SCHOOL", 200, agency_type=7),
        district("3620580", "NYC CHANCELLOR'S OFFICE", None, agency_type=3),
    ]
    empty = {name: -2 for name in finance("3600077") if name not in ("leaid", "fips")}
    site.tables[schools.FINANCE.format(year=2020)] += [
        {**finance("3600077"), **empty},
        finance("3600114", exp_total=6_000_000),
        finance("3620580", exp_total=34_000_000_000),
    ]
    result = await ask(
        settings, DISTRICTS, site, state="NY", name="New York City", sort_by="total_spending"
    )
    assert names(result)[0] == "NYC CHANCELLOR'S OFFICE"
    assert "finance" not in result.data["districts"][2]
    assert "under the ID 3620580" in result.data["note"]
    one = await ask(settings, DISTRICT, site, district_id="3600077")
    assert "finance" not in one.data["district"]
    assert "Money is from" not in one.data["note"]
    assert "finance file has no figures" in one.data["note"]
    assert "under the ID 3620580" in one.data["note"]
    none = await ask(settings, SCHOOLS, site, district="3620580")
    assert "under 32 geographic districts" in none.data["note"]
    other = await ask(settings, DISTRICTS, site, state="OH")
    assert "New York" not in other.data["note"]


async def test_a_ranking_without_figures_says_so_first(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", sort_by="technology_spending")
    assert result.data["note"].startswith(
        "None of these districts has a figure for technology_spending"
    )
    assert names(result)[:2] == ["Springfield City", "North Clark Local"]
    site = Site()
    site.tables[schools.POVERTY.format(year=2024)] = [poverty("0600007", 0.4)]
    result = await ask(settings, DISTRICTS, site, state="OH", sort_by="child_poverty")
    assert result.data["note"].startswith("None of these districts has a figure for child_poverty")
    assert names(result)[0] == "Springfield City"


@pytest.mark.parametrize("code", [2, 6, 7])
async def test_closed_ones_are_hidden_and_counted(settings: Settings, code: int) -> None:
    site = Site()
    site.tables[DISTRICT_FILE].append(
        district("3900020", "Wayne Local", 50, boundary_change_indicator=code)
    )
    site.tables[SCHOOL_FILE].append(school("390000100020", "Wayne High", 50, school_status=code))
    for capability, wanted in ((DISTRICTS, "Wayne Local"), (SCHOOLS, "Wayne High")):
        result = await ask(settings, capability, site, state="OH", name="Wayne")
        assert names(result) == []
        assert "also fit: 1. Set include_closed" in result.data["note"]
        result = await ask(
            settings, capability, site, state="OH", name="Wayne", include_closed=True
        )
        assert names(result) == [wanted]
        assert "include_closed" not in result.data["note"]
        every = await ask(settings, capability, site, state="OH")
        assert wanted not in names(every)
        assert "include_closed" not in every.data["note"]


async def test_a_component_district_is_regular_and_a_secondary_school_is_high(
    settings: Settings,
) -> None:
    site = Site()
    site.tables[DISTRICT_FILE].append(district("3900020", "Wayne Local", 50, agency_type=2))
    site.tables[SCHOOL_FILE].append(school("390000100020", "Wayne Academy", 50, school_level=7))
    found = await ask(settings, DISTRICTS, site, state="OH", district_type="regular")
    assert "Wayne Local" in names(found)
    assert "Wayne Academy" in names(await ask(settings, SCHOOLS, site, state="OH", level="high"))


async def test_a_city_can_be_in_the_mailing_address(settings: Settings) -> None:
    site = Site()
    site.tables[DISTRICT_FILE].append(district("3900020", "Wayne Local", 50, city_mailing="Xenia"))
    assert names(await ask(settings, DISTRICTS, site, city="Xenia, OH")) == ["Wayne Local"]


async def test_a_county_with_another_ending(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", county="Greene Parish")
    assert names(result) == ["North Clark Local"]


async def test_a_word_far_from_every_name_is_not_repaired(settings: Settings) -> None:
    for typed in ("Sprocket", "Clamp"):
        assert names(await ask(settings, DISTRICTS, name=typed)) == []
    assert names(await ask(settings, DISTRICTS, state="OH", city="Spokane")) == []


# One district


async def test_one_district(settings: Settings) -> None:
    result = await ask(settings, DISTRICT, district_id="3900001", trend_years=3)
    facts = result.data["district"]
    assert [(t["school_year"], t["students"]) for t in facts["trend"]] == [
        ("2024-25", 5000),
        ("2023-24", 5100),
        ("2022-23", 5200),
    ]
    assert facts["enrollment_change_percent"] == -3.8
    assert facts["enrollment_change_since"] == "2022-23"
    money = facts["finance"]
    assert money["school_year"] == "2020-21"
    assert money["current_spending_per_student"] == 15_000
    assert money["students_paid_for"] == 1000
    assert money["spending"] == {
        "total": 20_000_000,
        "current_total": 15_000_400,
        "student_transportation": 700_000,
    }
    assert money["capital_outlay"] == {"construction": 900_000}
    assert money["debt"] == {"long_term_at_end": 5_000_000}
    assert money["federal_revenue"] == {"title_i_low_income_students": 300_000}
    assert money["zero_or_not_reported"] == ["spending.technology_supplies_and_services"]
    assert facts["child_poverty"] == {
        "year": 2024,
        "residents_5_to_17": 2000,
        "residents_5_to_17_in_poverty": 540.94,
        "percent_in_poverty": 27.0,
        "residents": 9000,
    }
    assert facts["schools"] == {
        "school_year": "2025-26",
        "open_schools": 3,
        "by_level": {"High": 1, "Primary": 1, "Not reported": 1},
        "charter_schools": 0,
        "free_or_reduced_lunch_students": 660,
        "free_or_reduced_lunch_percent": 41.2,
        "schools_with_lunch_count": 2,
    }
    assert facts["technology"] == {
        "school_year": "2021-22",
        "schools_reporting": 2,
        "fiber_internet": 2,
        "wifi_in_every_classroom": 0,
        "students_take_devices_home": 0,
        "students_may_bring_devices": 0,
        "wifi_devices": 900,
    }
    assert facts["support_staff"] == {
        "school_year": "2021-22",
        "schools_reporting": 2,
        "nurses": 1.5,
    }
    assert not codes(result.data)
    assert result.primitives[0].identifiers == {"nces_district_id": "3900001"}
    assert result.source_urls[0].endswith("directory/2024/?leaid=3900001")
    assert "Civil Rights Data Collection" in result.attribution


async def test_a_state_with_a_leading_zero(settings: Settings) -> None:
    site = Site()
    result = await ask(settings, DISTRICT, site, district_id="600007", trend_years=1)
    facts = result.data["district"]
    assert facts["district_id"] == "0600007"
    assert facts["child_poverty"]["percent_in_poverty"] == 40.0
    assert "enrollment_change_percent" not in facts
    assert "finance file has no figures for this district" in result.data["note"]


def lunch_site(*counts: tuple[int, int | None, int | None]) -> Site:
    site = Site()
    site.tables[SCHOOL_FILE] = [
        school(
            f"39000010{number:04}",
            f"School {number}",
            heads,
            free_or_reduced_price_lunch=-1 if lunch is None else lunch,
            direct_certification=-1 if certified is None else certified,
        )
        for number, (heads, lunch, certified) in enumerate(counts)
    ]
    return site


async def test_a_few_schools_do_not_give_a_lunch_share(settings: Settings) -> None:
    site = lunch_site((100, 10, None), (400, None, 300), (300, None, 200), (200, None, None))
    result = await ask(settings, DISTRICT, site, district_id="3900001")
    facts = result.data["district"]["schools"]
    assert facts["free_or_reduced_lunch_students"] == 10
    assert facts["schools_with_lunch_count"] == 1
    assert facts["directly_certified_students"] == 500
    assert facts["schools_with_certified_count"] == 2
    assert facts["directly_certified_at_least_percent"] == 50.0
    assert not {
        "free_or_reduced_lunch_percent",
        "free_or_reduced_lunch_at_least_percent",
        "directly_certified_percent",
    } & {*facts}
    assert "Only 1 of 4 schools publish free_or_reduced_lunch_students" in result.data["note"]
    assert "Only 2 of 4 schools publish directly_certified_students" in result.data["note"]


async def test_certified_students_stand_in_for_lunch(settings: Settings) -> None:
    site = lunch_site((500, None, 300), (450, None, 200), (50, None, None))
    result = await ask(settings, DISTRICT, site, district_id="3900001")
    facts = result.data["district"]["schools"]
    assert facts["directly_certified_percent"] == 52.6
    assert "schools_with_lunch_count" not in facts
    assert "fewer than those who qualify" in result.data["note"]
    result = await ask(settings, DISTRICT, lunch_site((5, None, None)), district_id="3900001")
    assert "No school here publishes a count of poor students" in result.data["note"]


async def test_a_slow_older_year_only_leaves_a_gap(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(schools, "_EXTRA_SECONDS", 0.2)
    site = Site()

    async def slow(request: httpx.Request) -> httpx.Response:
        if "ccd/directory/2023" in request.url.path:
            await asyncio.sleep(5)
        return site(request)

    http = HttpGateway(settings, transport=httpx.MockTransport(slow), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    result: Any = await call_adapter(
        adapter, DISTRICT, {"district_id": "3900001", "trend_years": 3}
    )
    years = [one["school_year"] for one in result.data["district"]["trend"]]
    assert years == ["2024-25", "2022-23"]
    assert "The trend misses 2023-24" in result.data["note"]
    assert "finance" in result.data["district"]
    assert result.cache_ttl_seconds == 0
    # The ID may exist in the year that did not answer.
    with pytest.raises(UpstreamError, match="did not answer in time for 2023-24"):
        await call_adapter(adapter, DISTRICT, {"district_id": "3999999", "trend_years": 3})
    await http.close()


async def test_no_teachers_beside_students_is_not_a_count(settings: Settings) -> None:
    site = Site()
    none = {"teachers_total_fte": 0, "staff_total_fte": 0}
    site.tables[DISTRICT_FILE][0] |= none
    site.tables[schools.DISTRICTS.format(year=2023)][0] |= none
    facts = (await ask(settings, DISTRICT, site, district_id="3900001")).data["district"]
    assert "staff" not in facts
    assert facts["trend"][1] == {"school_year": "2023-24", "students": 5100, "school_count": 4}
    assert facts["trend"][2]["teachers"] == 100


async def test_the_poverty_file_may_keep_the_first_zero(settings: Settings) -> None:
    site = Site()
    path = schools.POVERTY.format(year=2024)
    site.tables[path] = [{**poverty("0600007", 0.4), "leaid": "0600007"}]
    facts = (await ask(settings, DISTRICT, site, district_id="0600007")).data["district"]
    assert facts["child_poverty"]["percent_in_poverty"] == 40.0


async def test_a_closed_district(settings: Settings) -> None:
    site = Site()
    path = schools.DISTRICTS.format(year=2024)
    site.tables[path] = [r for r in site.tables[path] if r["leaid"] != "3900004"]
    result = await ask(settings, DISTRICT, site, district_id="3900004")
    assert result.data["district"]["school_year"] == "2023-24"
    assert "last listed in 2023-24" in result.data["note"]
    assert "lists no child poverty under this ID" in result.data["note"]


async def test_an_unknown_district(settings: Settings) -> None:
    with pytest.raises(ResourceNotFound, match="3999999 in 2019-20 to 2024-25"):
        await ask(settings, DISTRICT, district_id="3999999")


async def test_parts_of_a_district_may_fail(settings: Settings) -> None:
    site = Site()
    site.broken = {"finance": 400, "crdc": 400}
    result = await ask(settings, DISTRICT, site, district_id="3900001")
    assert "finance" not in result.data["district"]
    assert "file with spending did not answer" in result.data["note"]
    assert "file with internet and devices did not answer" in result.data["note"]
    assert "has no figures" not in result.data["note"]
    assert result.cache_ttl_seconds == 0


# Schools


async def test_schools_of_a_state(settings: Settings) -> None:
    result = await ask(settings, SCHOOLS, state="OH")
    assert names(result) == [
        "Springfield High",
        "Lincoln Elementary",
        "Clark Charter H S",
        "Trade Center",
    ]
    first, second, third, last = result.data["schools"]
    assert first["school_year"] == "2025-26"
    assert first["phone"] == "(555) 555-0111"
    assert first["grades"] == "9 to 12"
    assert first["students_per_teacher"] == 24.0
    assert first["low_income_percent"] == 25.0
    assert first["county"] == "Clark County"
    assert first["county_and_map_year"] == "2024-25"
    assert first["latitude"] == 39.9
    assert first["charter"] is False
    assert second["grades"] == "PK to 5"
    assert third["low_income_percent"] == 40.0
    assert "counts fewer" in third["low_income_basis"]
    assert "county" not in last
    assert "county_and_map_year" not in last
    assert not codes(result.data)
    assert "County and map position are from 2024-25" in result.data["note"]
    assert "Civil Rights" not in result.attribution
    assert result.primitives[0].id == "us-schools:schools:390000100001"


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "OH", "level": "primary"}, ["Lincoln Elementary"]),
        ({"state": "OH", "grade": "PK"}, ["Lincoln Elementary"]),
        ({"state": "OH", "grade": "K"}, ["Lincoln Elementary"]),
        ({"state": "OH", "grade": "10"}, ["Springfield High", "Clark Charter H S", "Trade Center"]),
        ({"state": "OH", "charter": True}, ["Clark Charter H S"]),
        ({"state": "OH", "charter": False, "level": "high"}, ["Springfield High"]),
        ({"state": "OH", "school_type": "vocational"}, ["Trade Center"]),
        ({"city": "Dayton, Ohio"}, ["Clark Charter H S"]),
        ({"state": "OH", "name": "clark charter HS"}, ["Clark Charter H S"]),
        ({"state": "OH", "name": "Clark Charter High School"}, ["Clark Charter H S"]),
        ({"state": "OH", "district": "Clark Academy"}, ["Clark Charter H S"]),
        ({"district": "3900003"}, ["Clark Charter H S"]),
        ({"school_id": "390000100003"}, ["Closed High"]),
        ({"state": "OH", "name": "Closed", "include_closed": True}, ["Closed High"]),
        ({"state": "OH", "county": "Clark", "max_students": 350}, ["Clark Charter H S"]),
        ({"state": "OH", "min_low_income_percent": 80}, ["Lincoln Elementary"]),
    ],
)
async def test_school_filters(
    settings: Settings, options: dict[str, Any], expected: list[str]
) -> None:
    assert names(await ask(settings, SCHOOLS, **options)) == expected


async def test_schools_without_a_poor_count_are_named(settings: Settings) -> None:
    result = await ask(settings, SCHOOLS, state="OH", min_low_income_percent=30)
    assert names(result) == ["Lincoln Elementary", "Clark Charter H S"]
    assert "1 schools without a count of poor students" in result.data["note"]


async def test_schools_judged_by_other_aid_are_counted(settings: Settings) -> None:
    result = await ask(settings, SCHOOLS, state="OH", min_low_income_percent=30)
    assert "1 of the 4 schools publish only students on other aid" in result.data["note"]
    result = await ask(settings, SCHOOLS, district="3900001", min_low_income_percent=30)
    assert "other aid" not in result.data["note"]


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SCHOOLS, {"district": "3900001", "state": "WA"}),
        (SCHOOLS, {"school_id": "390000100001", "state": "WA"}),
        (SCHOOLS, {"school_id": "390000100001", "district": "3900003"}),
        (COLLEGES, {"college_id": "100001", "state": "TX"}),
    ],
)
async def test_an_id_of_another_state(
    settings: Settings, capability: str, options: dict[str, Any]
) -> None:
    result = await ask(settings, capability, **options)
    assert names(result) == []
    assert "This ID belongs to another state or district" in result.data["note"]


async def test_an_id_with_its_own_state(settings: Settings) -> None:
    found = await ask(settings, SCHOOLS, district="3900003", state="OH")
    assert names(found) == ["Clark Charter H S"]
    assert names(await ask(settings, COLLEGES, college_id="100001", state="OH"))


async def test_a_county_without_a_district_office_has_a_name(settings: Settings) -> None:
    site = Site()
    site.tables[SCHOOL_FILE] = [
        school("080000100001", "Example High", 500, county_code="8014", state_location="CO")
    ]
    result = await ask(settings, SCHOOLS, site, state="CO", county="Broomfield")
    assert result.data["schools"][0]["county"] == "Broomfield County"


async def test_title_i_status_comes_from_its_last_year(settings: Settings) -> None:
    result = await ask(settings, SCHOOLS, state="OH")
    assert "Title I status and magnet were last published for 2021-22" in result.data["note"]
    site = Site()
    site.tables[schools.SCHOOLS.format(year=2021)] = [
        school("390000100001", "Springfield High", 1100, title_i_status=5, magnet=0)
    ]
    result = await ask(settings, SCHOOLS, site, state="OH", include_details=True)
    first, second = result.data["schools"][:2]
    assert first["title_i_and_magnet"] == {
        "school_year": "2021-22",
        "title_i_status": schools._LABELS["title_i_status"]["5"],
        "magnet": False,
    }
    assert "title_i_and_magnet" not in second
    assert "last published" not in result.data["note"]


async def test_school_details(settings: Settings) -> None:
    result = await ask(settings, SCHOOLS, state="OH", include_details=True)
    first, second = result.data["schools"][:2]
    assert first["technology"] == {
        "school_year": "2021-22",
        "fiber_internet": True,
        "wifi_in_every_classroom": False,
        "wifi_devices": 900,
    }
    assert first["support_staff"] == {"school_year": "2021-22", "nurses": 1.5}
    assert second["technology"] == {"school_year": "2021-22", "fiber_internet": True}
    assert "support_staff" not in second
    assert "Civil Rights" in result.attribution


async def test_no_school(settings: Settings) -> None:
    result = await ask(settings, SCHOOLS, state="WY")
    assert result.data["schools"] == []
    assert "No public school fits" in result.data["note"]
    assert "private schools are missing" in result.data["note"]


async def test_a_file_that_already_has_places_is_enough(settings: Settings) -> None:
    site = Site()
    for row in site.tables[schools.SCHOOLS.format(year=2025)]:
        row["county_code"] = "39023"
    result = await ask(settings, SCHOOLS, site, state="OH")
    assert schools.SCHOOLS.format(year=2024) not in site.paths()
    assert result.data["schools"][0]["county_and_map_year"] == "2025-26"
    assert "map position" not in result.data["note"]


# Colleges


@pytest.mark.parametrize(
    ("printed", "facts"),
    [
        ("www.example.edu", {"website": "https://www.example.edu"}),
        ("HTTPS:/WWW.EXAMPLE.EDU/a", {"website": "https://www.example.edu/a"}),
        ("www.facebook.com/exampleu", {"web_page": "https://www.facebook.com/exampleu"}),
        (
            "www.example.edu; www.example.org",
            {
                "website": "https://www.example.edu",
                "website_text": "www.example.edu; www.example.org",
            },
        ),
        ("none", {}),
        ("ask the office", {"website_text": "ask the office"}),
        ("", {}),
    ],
)
def test_x1_college_website_is_one_address_of_the_college(printed: str, facts: dict) -> None:
    row = {"unitid": 1, "inst_name": "Example College", "url_school": printed}
    row["url_application"] = "www.example.edu/apply now"
    one = schools._college(row, 2024)
    keys = ("website", "web_page", "website_text")
    assert {key: one[key] for key in keys if key in one} == facts
    # A link that is no plain address stays as it is printed.
    assert "www.example.edu/apply now" in one["pages"].values()


async def test_a_college(settings: Settings) -> None:
    result = await ask(settings, COLLEGES, name="SSU")
    (one,) = result.data["colleges"]
    assert one["name"] == "Springfield State University"
    assert one["also_called"] == ["SSU", "Clark State"]
    assert one["phone"] == "(555) 555-0122"
    assert "phone_label" not in one
    assert one["website"] == "https://www.example.org/"
    assert one["pages"] == {"application_page": "https://apply.example.org"}
    assert one["address"] == "3 College Rd, Springfield, OH 43001-1234"
    assert one["chief_administrator"] == "Pat Example"
    assert one["chief_administrator_title"] == "President"
    assert one["ein"] == "001234567"
    assert one["students"] == 21_000
    assert one["enrollment"] == {
        "school_year": "2024-25",
        "total": 21_000,
        "full_time": 15_000,
        "part_time": 6000,
    }
    assert one["students_per_faculty"] == 17
    assert one["students_per_faculty_year"] == "2024-25"
    assert one["finance"] == {"school_year": "2023-24", "total_revenue": 5_000_000}
    assert one["tuition"]["school_year"] == "2023-24"
    prices = one["tuition"]["prices"]
    assert [(p["level"], p["tuition_and_fees"], p["for"]) for p in prices] == [
        ("undergraduate", 9000, ["in_district", "in_state"]),
        ("undergraduate", 20_000, ["out_of_state"]),
        ("graduate", 11_000, ["in_state"]),
    ]
    assert not codes(result.data)
    assert result.primitives[0].website == "https://www.example.org/"
    assert "Integrated Postsecondary" in result.attribution
    assert "can have changed since" in result.data["note"]


async def test_an_owner_phone_has_a_label_and_an_extension(settings: Settings) -> None:
    result = await ask(settings, COLLEGES, name="Clark Beauty")
    (one,) = result.data["colleges"]
    assert one["phone"] == "(555) 555-0133 ext. 0042"
    assert "may be a personal phone" in one["phone_label"]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "OH"}, ["Springfield State University", "Clark Beauty School"]),
        ({"control": "for_profit"}, ["Clark Beauty School"]),
        ({"length": "less_than_two_year"}, ["Clark Beauty School"]),
        ({"size": "1000_to_4999"}, ["Example A & M College"]),
        ({"historically_black": True}, ["Example A & M College"]),
        ({"college_id": "100003"}, ["Closed College"]),
        ({"name": "closed", "include_closed": True}, ["Closed College"]),
        ({"name": "Example A&M"}, ["Example A & M College"]),
        ({"name": "example AM"}, ["Example A & M College"]),
        ({"state": "OH", "max_tuition": 9000}, ["Springfield State University"]),
        ({"state": "OH", "min_tuition": 9001}, []),
        ({"city": "Springfield", "zip": "43001", "state": "TX"}, ["Example A & M College"]),
        ({"county": "Clark", "state": "TX"}, ["Example A & M College"]),
    ],
)
async def test_college_filters(
    settings: Settings, options: dict[str, Any], expected: list[str]
) -> None:
    assert names(await ask(settings, COLLEGES, **options)) == expected


async def test_a_closed_college_is_counted(settings: Settings) -> None:
    result = await ask(settings, COLLEGES, name="Closed College")
    assert names(result) == []
    assert "colleges that also fit: 1. Set include_closed" in result.data["note"]


async def test_the_average_price_stands_in_for_a_published_one(settings: Settings) -> None:
    site = Site()
    for row in site.tables[schools.TUITION.format(year=2023)]:
        row["tuition_fees_published"] = -1
    found = await ask(settings, COLLEGES, site, state="OH", max_tuition=9000)
    assert names(found) == ["Springfield State University"]


async def test_colleges_without_a_yearly_price_are_counted(settings: Settings) -> None:
    result = await ask(settings, COLLEGES, max_tuition=10_000)
    assert "2 colleges without a yearly undergraduate tuition" in result.data["note"]


async def test_college_figures_may_fail(settings: Settings) -> None:
    site = Site()
    site.broken = {"ipeds/finance": 400}
    result = await ask(settings, COLLEGES, site, college_id="100001")
    assert "finance" not in result.data["colleges"][0]
    assert "file with budgets did not answer" in result.data["note"]
    assert result.cache_ttl_seconds == 0


# Years, values and options


async def test_a_file_can_miss_the_newest_year(settings: Settings) -> None:
    site = Site()
    site.tables[schools.POVERTY.format(year=2023)] = site.tables.pop(
        schools.POVERTY.format(year=2024)
    )
    result = await ask(settings, DISTRICTS, site, state="OH")
    assert result.data["districts"][0]["child_poverty"]["year"] == 2023


async def test_a_new_year_is_found_without_a_change(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(YEARS, schools.DISTRICTS, "1986&ndash;2026")
    site = Site()
    site.tables[schools.DISTRICTS.format(year=2026)] = [district("3900001", "New Name", 10)]
    result = await ask(settings, DISTRICTS, site, state="OH")
    assert result.data["districts"][0]["school_year"] == "2026-27"


async def test_a_file_that_is_gone_is_an_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(YEARS, schools.COLLEGES)
    with pytest.raises(UpstreamError, match="no longer lists the file"):
        await ask(settings, COLLEGES)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (-1, None),
        ("-2", None),
        ("-3.000", None),
        (-4, -4),
        (-2500, -2500),
        ("4.500", 4.5),
        ("4.000", 4),
        (0, 0),
        (None, None),
        (True, None),
        ("n/a", None),
        ("nan", None),
    ],
)
def test_missing_codes(value: Any, expected: Any) -> None:
    assert schools._number(value) == expected


def test_an_unknown_code_is_shown_as_a_code() -> None:
    assert schools._published({"school_type": 42}, "school_type") == "Code 42"


@pytest.mark.parametrize(
    ("model", "options"),
    [
        (schools.DistrictSearch, {"state": "Narnia"}),
        (schools.DistrictSearch, {"sort_by": "food_spending"}),
        (schools.DistrictSearch, {"city": "Dayton, OH", "state": "TX"}),
        (schools.DistrictSearch, {"name": "--"}),
        (schools.DistrictSearch, {"limit": 101}),
        (schools.DistrictSearch, {"surprise": 1}),
        (schools.DistrictGet, {"district_id": "12"}),
        (schools.DistrictGet, {"district_id": "3900001", "trend_years": 16}),
        (schools.SchoolSearch, {}),
        (schools.SchoolSearch, {"district": "Springfield"}),
        (schools.CollegeSearch, {"max_tuition": 200_001}),
    ],
)
def test_wrong_options(model: Callable[..., Any], options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        model(**options)


def test_every_number_has_a_maximum(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
    assert "ODC-By 1.0" in str(adapter.descriptor.license)
    for capability in adapter.descriptor.capabilities:
        assert capability.summary.endswith("?")
        for option in capability.input_model.model_json_schema()["properties"].values():
            assert option.get("description")
            for kind in option.get("anyOf", [option]):
                if kind.get("type") in ("integer", "number"):
                    assert "maximum" in kind


async def test_an_answer_without_a_count_is_an_error(settings: Settings) -> None:
    site = Site()

    def handler(request: httpx.Request) -> httpx.Response:
        reply = site(request)
        if "directory" not in request.url.path:
            return reply
        return httpx.Response(200, json={"results": []})

    with pytest.raises(UpstreamError, match="how many"):
        await ask(settings, "districts.search", handler, state="OH")


@pytest.mark.parametrize(
    ("capability", "file", "column"),
    [
        ("districts.search", schools.DISTRICTS.format(year=2024), "lea_name"),
        ("schools.search", schools.SCHOOLS.format(year=2025), "school_name"),
        ("colleges.search", schools.COLLEGES.format(year=2025), "inst_name"),
    ],
)
async def test_a_renamed_column_is_an_error(
    settings: Settings, capability: str, file: str, column: str
) -> None:
    site = Site()
    for row in site.tables[file]:
        row["new_name"] = row.pop(column)
    with pytest.raises(UpstreamError, match=column):
        await ask(settings, capability, site, state="OH")


async def test_a_zero_count_is_an_empty_answer(settings: Settings) -> None:
    result = await ask(settings, "colleges.search", state="WY")
    assert (result.data["colleges"], result.data["total"]) == ([], 0)


async def test_a_file_that_is_no_longer_listed_is_an_error(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(YEARS, schools.DISTRICTS)
    with pytest.raises(UpstreamError, match="no longer lists"):
        await ask(settings, "districts.get", district_id="3900001")


# Programs and English learners


async def test_colleges_that_teach_a_program(settings: Settings) -> None:
    result = await ask(settings, COLLEGES, program="Welding", state="OH")
    assert names(result) == ["Clark Beauty School", "Springfield State University"]
    held = result.data["colleges"][1]["program_graduates"]
    assert (held["school_year"], held["total"]) == ("2023-24", 8)
    assert held["programs"][0] == {
        "cip_code": "480508",
        "title": "Welding Technology/Welder",
        "graduates": 7,
    }
    assert "The most graduates come first" in result.data["note"]
    one = await ask(settings, COLLEGES, program="49.0102", state="OH")
    assert names(one) == ["Springfield State University"]


@pytest.mark.parametrize("program", ["zzqqy", "49", "990000", "the school"])
async def test_an_unknown_program_is_an_error(settings: Settings, program: str) -> None:
    with pytest.raises(InvalidOptions):
        await ask(settings, COLLEGES, program=program)


def test_program_words_fit_titles() -> None:
    assert "010606" not in schools._programs("nursing")
    assert "513801" in schools._programs("nurses")
    assert schools._programs("HVAC") and schools._programs("truck driving")
    assert "490102" in schools._programs("pilots")


async def test_a_changed_program_file_is_an_error(settings: Settings) -> None:
    site = Site()
    for row in site.tables[schools.PROGRAMS.format(year=2023)]:
        del row["awards_6digit"]
    with pytest.raises(UpstreamError, match="file of programs"):
        await ask(settings, COLLEGES, site, program="welding")


async def test_english_learners_carry_their_own_year(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, state="OH", sort_by="english_learners")
    first = result.data["districts"][0]
    assert first["english_language_learners"] == 600
    assert first["english_language_learners_year"] == "2021-22"
    assert first["english_language_learners_percent"] == 12.0
    assert "2 of 4 have no count" in result.data["note"]
    result = await ask(settings, DISTRICTS, state="OH", min_english_learners=100)
    assert names(result) == ["Springfield City"]
    assert "2 districts without a count of them were left out" in result.data["note"]
    one = await ask(settings, "districts.get", district_id="3900001")
    assert one.data["district"]["english_language_learners"] == 600


async def test_a_newer_count_of_english_learners_wins(settings: Settings) -> None:
    site = Site()
    site.tables[schools.DISTRICTS.format(year=2024)][0]["english_language_learners"] = 700
    result = await ask(settings, DISTRICTS, site, state="OH", min_english_learners=1)
    assert names(result) == ["Springfield City"]
    assert result.data["districts"][0]["english_language_learners_year"] == "2024-25"
