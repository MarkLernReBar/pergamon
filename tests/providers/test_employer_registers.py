from __future__ import annotations

import csv
import io
import re
import zipfile
from datetime import date
from typing import Any
from zlib import crc32

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers import employer_registers
from pergamon.providers.employer_registers import build_adapters

PLANS = "headcounts.search"
OREGON = "size_ranges.search"
NEW_YORK = "public_works.search"
FILE = re.compile(r"/FOIA%20Files/(\d{4})/Latest/(F_5500(?:_SF)?)_\1_Latest\.zip")
FORMS = {form.file: form for form in employer_registers._FORMS}
KEYS = [*employer_registers._KEPT, "entity", "signer"]


@pytest.fixture(autouse=True)
def _fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    monkeypatch.setattr(employer_registers, "_newest_year", lambda: 2025)
    monkeypatch.setattr(employer_registers, "_COMMON", 2)


def _plan(name: str, active: int | str, **changes: str) -> dict[str, str]:
    row = {
        "ein": f"{crc32(name.encode()) % 10**9:09d}",
        "plan": "001",
        "start": "2025-01-01",
        "finish": "2025-12-31",
        "active": str(active),
        "name": name,
        "city": "SPRINGFIELD",
        "state": "OH",
        "zip": "455021234",
        "phone": "5555550100",
        "naics": "238220",
        "pension": "2E2J",
        "filing": f"2026{crc32(f'{name}{active}'.encode())}",
        "received": "2026-07-01",
        "entity": "single",
        "signer": "ROBIN SAMPLE",
    }
    return row | changes


def _zip(file: str, rows: list[dict[str, str]], drop: str = "") -> bytes:
    form, text = FORMS[file], io.StringIO()
    columns = [*form.columns, form.signer]
    writer = csv.writer(text)
    writer.writerow([column for column in columns if column != drop])
    for row in rows:
        entity = {"single": form.single, "shared": "9", "pooled": form.pooled}[row["entity"]]
        cells = [(row | {"entity": entity}).get(key, "") for key in KEYS]
        writer.writerow([c for column, c in zip(columns, cells, strict=True) if column != drop])
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"{file.lower()}_layout.txt", "1,ACK_ID")
        archive.writestr(f"{file.lower()}_latest.csv", text.getvalue())
    return packed.getvalue()


LARGE = [
    _plan("Copper Kettle Mfg., Inc.", 180, ein="111111111", pension="", welfare="4A4D"),
    _plan("Copper Kettle Mfg., Inc.", 150, ein="111111111", plan="002"),
    _plan("NORTHWIND PLUMBING CO", 90, ein="222222222", start="2024-02-01", received="2025-02-01"),
    _plan("NORTHWIND PLUMBING CO", 75, ein="222222222"),
    _plan("SAMPLE TRADES BENEFIT FUND", 9_000, ein="333333333", state="DC", city="WASHINGTON"),
    _plan("SEVERAL OWNERS LLC", 700, entity="shared"),
    _plan("SAMPLE POOLED ACCOUNT", "", entity="pooled"),
    _plan("OLD LATE FILER LLC", 60, start="2019-01-01"),
]
SMALL = [
    _plan("TINY EXAMPLE STUDIO LLC", 4, ein="444444444", city="St. Paul", state="MN"),
    _plan("BLUE HERON HEATING", 52, ein="555555555", dba="KETTLEWORKS"),
    _plan("ROBIN SAMPLE, D.D.S.", 60, ein="666666666"),
    _plan("ENDED EXAMPLE INC", 0, ein="777777777", final="1"),
    _plan("BLANK EXAMPLE INC", "", ein="888888888"),
]


def _files(large: list[dict[str, str]] = LARGE, small: list[dict[str, str]] = SMALL) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        found = FILE.fullmatch(request.url.raw_path.decode())
        assert found and request.url.host == "www.askebsa.dol.gov"
        if found[1] == "2031":
            return httpx.Response(404)
        content = _zip(found[2], large if found[2] == "F_5500" else small)
        return httpx.Response(200, content=content)

    return handler


async def _call(settings: Settings, handler: Any, capability: str, **options: Any) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        (adapter,) = build_adapters(settings, http)
        return await call_adapter(adapter, capability, options)
    finally:
        await http.close()


def _names(result: Any) -> list[str]:
    return [row["employer"] for row in result.data["employers"]]


# Benefit plans


async def test_one_row_for_each_employer_with_its_largest_plan(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, company="copper kettle mfg")
    (row,) = result.data["employers"]
    assert row["count"] == 180
    assert row["counts"] == "active participants in the employer's largest benefit plan"
    assert row["count_is"] == "floor"
    assert (row["as_of"], row["city"], row["state"], row["zip"]) == (
        "2025-12-31",
        "SPRINGFIELD",
        "OH",
        "45502",
    )
    assert (row["ein"], row["phone"], row["plans_filed"]) == ("11-1111111", "555-555-0100", 2)
    assert row["plan_kinds"] == ["health", "dental"]
    assert row["form"] == "Form 5500"
    assert row["record_url"].endswith("/2025/Latest/F_5500_2025_Latest.zip")
    assert row["name_match"] == "same name"
    assert "not the total staff" in result.data["note"]
    assert len(result.source_urls) == 2
    assert result.primitives[0].identifiers == {"ein": "11-1111111"}


async def test_the_newest_filing_of_a_plan_counts(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, ein="22-2222222")
    assert [row["count"] for row in result.data["employers"]] == [75]


async def test_employers_in_a_place_by_size(settings: Settings) -> None:
    result = await _call(
        settings, _files(), PLANS, city="Springfield, Ohio", min_people=50, max_people=200
    )
    assert _names(result) == [
        "Copper Kettle Mfg., Inc.",
        "NORTHWIND PLUMBING CO",
        "BLUE HERON HEATING",
    ]
    assert result.data["total"] == result.page.total == 3
    assert result.data["left_out"] == {"employers_named_like_a_person": 1}
    assert result.data["plans_shared_by_several_employers"] == 1
    assert "ROBIN" not in str(result.data["employers"])
    assert "a company with more people than max_people" in result.data["note"]


async def test_pages_continue(settings: Settings) -> None:
    first = await _call(settings, _files(), PLANS, state="Ohio", limit=2)
    second = await _call(
        settings, _files(), PLANS, state="Ohio", limit=2, offset=first.page.next_cursor
    )
    assert [*_names(first), *_names(second)] == [
        "Copper Kettle Mfg., Inc.",
        "NORTHWIND PLUMBING CO",
        "BLUE HERON HEATING",
    ]
    assert second.page.next_cursor is None
    past = await _call(settings, _files(), PLANS, state="Ohio", offset=50)
    assert past.data["employers"] == []
    assert "offset is past the last of 3" in past.data["note"]


async def test_a_trade_name_and_other_spellings_find_the_employer(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, company="Kettle Works")
    assert _names(result) == ["BLUE HERON HEATING"]
    result = await _call(settings, _files(), PLANS, company="Blue Heron Htg. Co")
    assert _names(result) == ["BLUE HERON HEATING"]
    result = await _call(settings, _files(), PLANS, company="Kettle")
    assert result.data["employers"][0]["name_match"] == "holds every word of the name"
    result = await _call(settings, _files(), PLANS, city="Saint Paul", state="MN")
    assert _names(result) == ["TINY EXAMPLE STUDIO LLC"]


async def test_the_phone_of_a_very_small_firm_is_withheld(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, company="Tiny Example Studio")
    (row,) = result.data["employers"]
    assert (row["count"], row["phone"]) == (4, None)
    assert "address" not in row


async def test_a_blank_number_and_an_ended_plan_have_a_reason(settings: Settings) -> None:
    blank = await _call(settings, _files(), PLANS, company="Blank Example")
    assert blank.data["employers"][0]["count"] is None
    assert "blank" in blank.data["employers"][0]["count_reason"]
    ended = await _call(settings, _files(), PLANS, company="Ended Example")
    assert ended.data["employers"][0]["count"] == 0
    assert "last filing" in ended.data["employers"][0]["count_reason"]


async def test_a_fund_is_not_called_a_floor(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, state="DC")
    assert result.data["employers"][0]["count_is"] == "may be members, not staff"


async def test_no_filing_points_to_the_year_before(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, company="Unlisted Example Works")
    assert result.data["employers"] == []
    assert "set plan_year to 2024" in result.data["note"]


async def test_industry_words_become_codes(settings: Settings) -> None:
    metal = _plan("SAMPLE METAL SHOP LLC", 80, naics="332900")
    result = await _call(settings, _files([*LARGE, metal]), PLANS, industry="plumbing", state="OH")
    assert "NORTHWIND PLUMBING CO" in _names(result)
    assert "SAMPLE METAL SHOP LLC" not in _names(result)
    assert "238220" in result.data["note"]
    with pytest.raises(InvalidOptions, match="not a known kind of business"):
        await _call(settings, _files(), PLANS, industry="qqqq zzzz")


async def test_a_wider_code_on_a_filing_is_named(settings: Settings) -> None:
    rows = [
        *LARGE,
        _plan("SAMPLE CABINET WORKS LLC", 90, naics="337000"),
        _plan("SAMPLE KITCHEN STORE LLC", 95, naics="444190"),
    ]
    # Makers of cabinets have no code of their own on the form. Shops that sell them do.
    makers = await _call(settings, _files(rows), PLANS, industry="cabinet makers", state="OH")
    assert _names(makers) == ["SAMPLE CABINET WORKS LLC"]
    assert makers.data["employers"][0]["naics_match"] == "wider code"
    assert "1 of these 1 employers file a wider code (337000" in makers.data["note"]
    exact = await _call(settings, _files(rows), PLANS, naics="444190")
    assert exact.data["employers"][0]["naics_match"] == "asked code"
    assert "wider code" not in exact.data["note"]


async def test_a_year_without_files(settings: Settings) -> None:
    with pytest.raises(InvalidOptions, match="Try 2025"):
        await _call(settings, _files(), PLANS, plan_year=2031)


@pytest.mark.parametrize(
    ("file", "match"),
    [
        (b"<html>blocked</html>", "not a ZIP"),
        (_zip("F_5500", LARGE, drop="TOT_ACTIVE_PARTCP_CNT"), "TOT_ACTIVE_PARTCP_CNT"),
        (_zip("F_5500", []), "no filings"),
        (_zip("F_5500", [_plan("ODD EXAMPLE", "about ten")]), "not a number"),
        (_zip("F_5500", LARGE)[:-40], "not a ZIP"),
    ],
)
async def test_an_unreadable_file_is_an_error(settings: Settings, file: bytes, match: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "F_5500_SF" in request.url.path:
            return httpx.Response(200, content=_zip("F_5500_SF", SMALL))
        return httpx.Response(200, content=file)

    with pytest.raises(UpstreamError, match=match):
        await _call(settings, handler, PLANS, company="Copper Kettle")


@pytest.mark.parametrize(
    "options",
    [
        {"min_people": 10, "max_people": 5},
        {"company": "Example", "ein": "111111111"},
        {"city": "Austin, TX", "state": "OH"},
        {"state": "Nowhere"},
        {"industry": "roofing", "naics": "238"},
        {"company": "--"},
        {"limit": 0},
    ],
)
async def test_bad_options(settings: Settings, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        await _call(settings, _files(), PLANS, **options)


@pytest.mark.parametrize(
    ("name", "person"),
    [
        ("Robin Q Sample", True),
        ("ROBIN SAMPLE, M.D.", True),
        ("DR. ROBIN SAMPLE", True),
        ("Robin Sample Construction", False),
        ("SAMPLE & SAMPLE", False),
        ("EXAMPLE HOLDINGS LLC", False),
        (", MD", False),
        ("SAMPLE, EXAMPLE, NORRIS, ALDER", False),
        ("ST. ROBIN SCHOLARS", False),
        ("ROBIN TECHNOLOGY", False),
        ("ROBIN SAMPLE, LMFT", True),
    ],
)
def test_names_of_people(name: str, person: bool) -> None:
    assert employer_registers._is_person(name) is person


# Oregon


def _employer(name: str, band: str, **changes: str) -> dict[str, str]:
    row = {
        "employer_num": "1000001",
        "legal_business_name": name,
        "ownership": "50",
        "entity_code": "2",
        "naics": "238160",
        "naics_description": "ROOFING CONTRACTORS",
        "employees_range": band,
        "ppb_city": "BEND",
        "ppb_state": "OR",
        "ppb_zip": "97701",
        "phone_area": "555",
        "phone": "5550100",
        "mail_city": "RENO",
        "mail_state": "NV",
    }
    return row | changes


def _oregon(rows: list[dict[str, str]], groups: Any = None, seen: Any = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/resource/q9zj-c8r2.json"
        soql = request.url.params["$query"]
        if seen is not None:
            seen.append(soql)
        body = groups if "group by" in soql else rows
        updated = {"Last-Modified": "Tue, 03 Nov 2026 23:06:33 GMT"}
        return httpx.Response(200, json=body, headers=updated)

    return handler


GROUPS = [
    {"ownership": "50", "entity_code": "2", "n": "2"},
    {"ownership": "50", "entity_code": "1", "n": "4"},
    {"ownership": "30", "entity_code": "3", "n": "1"},
    {"n": "1"},
]


async def test_oregon_lists_employers_with_a_size_range(settings: Settings) -> None:
    seen: list[str] = []
    rows = [_employer("SAMPLE ROOFING INC", "50-99"), _employer("LARGE EXAMPLE LLC", "100-499")]
    result = await _call(
        settings,
        _oregon(rows, GROUPS, seen),
        OREGON,
        city="Bend",
        naics="238",
        min_people=50,
        max_people=200,
    )
    first, second = result.data["employers"]
    assert first["count"] is None
    assert (first["count_from"], first["count_to"], first["count_is"]) == (50, 99, "range")
    assert (first["as_of"], first["city"], first["phone"]) == ("2026-11-03", "BEND", "555-555-0100")
    assert first["record_url"].endswith("q9zj-c8r2.json?employer_num=1000001")
    assert (first["whole_range_fits"], second["whole_range_fits"]) == (True, False)
    assert result.data["total"] == 2
    assert result.data["left_out"] == {
        "people_who_employ_in_their_own_name": 4,
        "government_employers": 2,
    }
    listing = seen[-1]
    assert "employees_range in ('50-99', '100-499')" in listing
    assert "replace(upper(ppb_city), ' ', '') = 'BEND'" in listing
    assert "starts_with(naics, '238')" in listing
    assert "entity_code not in ('1', '4', 'D')" in listing


async def test_oregon_finds_a_company_by_name(settings: Settings) -> None:
    seen: list[str] = []
    rows = [
        _employer("O'SAMPLE ROOFING SUPPLY", "1-10"),
        _employer("OSAMPLE ROOFING INC", "500 or more", ppb_state="XX", ppb_city="NA"),
        _employer("ROBIN EXAMPLE", "1-10", dba_name="OSAMPLE ROOFING", entity_code="1"),
        _employer("COSAMPLER ROOFINGTON", "1-10"),
    ]
    result = await _call(settings, _oregon(rows, seen=seen), OREGON, company="O'Sample Roofing")
    assert _names(result) == ["OSAMPLE ROOFING INC", "O'SAMPLE ROOFING SUPPLY"]
    far, small = result.data["employers"]
    assert (far["count_from"], far["count_to"]) == (500, None)
    assert (far["city"], far["mailing_city"]) == (None, "RENO")
    assert small["phone"] is None
    assert result.data["left_out"] == {"people_who_employ_in_their_own_name": 1}
    assert "like '%OSAMPLE%'" in seen[0]


async def test_oregon_keeps_an_unknown_size_apart(settings: Settings) -> None:
    rows = [_employer("SAMPLE ROOFING INC", "unavailable")]
    result = await _call(settings, _oregon(rows), OREGON, company="Sample Roofing")
    (row,) = result.data["employers"]
    assert (row["count_from"], row["count_to"]) == (None, None)
    assert "unavailable" in row["count_reason"]


@pytest.mark.parametrize(
    "rows",
    [
        {"status": "ok"},
        [{"message": "moved"}],
        [_employer("SAMPLE ROOFING INC", "20-49")],
    ],
)
async def test_oregon_replies_that_cannot_be_read(settings: Settings, rows: Any) -> None:
    with pytest.raises(UpstreamError):
        await _call(settings, _oregon(rows), OREGON, company="Sample Roofing")


async def test_oregon_counts_without_rows_are_an_error(settings: Settings) -> None:
    with pytest.raises(UpstreamError, match="then sent none"):
        await _call(settings, _oregon([], GROUPS), OREGON, city="Bend")


async def test_a_refused_query_is_an_error(settings: Settings) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "No such column"})

    with pytest.raises(UpstreamRejected):
        await _call(settings, handler, OREGON, city="Bend")


# New York


def _week(name: str, day: str, lines: int, hours: float, **changes: str) -> dict[str, str]:
    row = {
        "account": name,
        "week_ending_date": f"2026-11-{day}T00:00:00.000",
        "lines": str(lines),
        "regular": str(hours),
        "overtime": "2.5",
        "projects": "3",
    }
    return row | changes


def _payrolls(weeks: Any, seen: list[str] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/resource/w2zp-sf2x.json"
        soql = request.url.params["$query"]
        if seen is not None:
            seen.append(soql)
        if "min(week_ending_date)" in soql:
            body: Any = [{"first": "2026-01-01T00:00:00.000", "last": "2027-01-01T00:00:00.000"}]
        elif "as place" in soql:
            body = [{"account": "Sample Paving, LLC", "place": "BUFFALO", "lines": "50"}]
        else:
            body = weeks
        return httpx.Response(200, json=body)

    return handler


async def test_new_york_lines_are_not_called_people(settings: Settings) -> None:
    seen: list[str] = []
    weeks = [
        _week("Sample Paving, LLC", "14", 20, 300),
        _week("Sample Paving, LLC", "21", 30, 280),
        _week("Example Electric Co.", "21", 5, 40),
        _week("Robin Q Sample", "21", 2, 16),
        _week("", "21", 1, 8),
    ]
    result = await _call(
        settings,
        _payrolls(weeks, seen),
        NEW_YORK,
        city="Buffalo",
        trade="laborer",
        week_from="2026-11-08",
        week_to="2026-11-21",
    )
    assert _names(result) == ["Sample Paving, LLC", "Example Electric Co."]
    row = result.data["employers"][0]
    assert row["count"] is None
    assert row["counts"].endswith("not people")
    assert (row["payroll_lines"], row["hours"], row["weeks_with_payroll"]) == (50, 585.0, 2)
    assert row["busiest_week"] == {
        "week_ending": "2026-11-21",
        "payroll_lines": 30,
        "hours": 282.5,
        "projects": 3,
    }
    assert (row["as_of"], row["project_cities"], row["city"]) == ("2026-11-21", ["BUFFALO"], None)
    assert result.data["left_out"] == {
        "contractors_named_like_a_person": 1,
        "weekly_totals_without_a_name": 1,
    }
    assert "between '2026-11-08' and '2026-11-21'" in seen[0]
    assert "upper(project_city) = 'BUFFALO'" in seen[0]
    assert "upper(work_category) like '%LABORER%'" in seen[0]


async def test_new_york_without_payrolls_says_what_the_table_holds(settings: Settings) -> None:
    result = await _call(settings, _payrolls([]), NEW_YORK, week_to="2016-12-01")
    assert result.data["employers"] == []
    assert "from 2026-01-01 to 2027-01-01" in result.data["note"]


@pytest.mark.parametrize("weeks", [{"status": "ok"}, [{"message": "moved"}], "blocked"])
async def test_new_york_replies_that_cannot_be_read(settings: Settings, weeks: Any) -> None:
    with pytest.raises(UpstreamError):
        await _call(settings, _payrolls(weeks), NEW_YORK)


async def test_new_york_dates_are_checked(settings: Settings) -> None:
    for first, last in (("2026-11-21", "2026-11-08"), ("2026-01-01", "2026-11-08")):
        with pytest.raises(ValidationError):
            await _call(settings, _payrolls([]), NEW_YORK, week_from=first, week_to=last)
    options = employer_registers.NewYorkContractors(week_to=date(2026, 11, 28))
    assert options.weeks == (date(2026, 10, 31), date(2026, 11, 28))


@pytest.mark.parametrize(
    ("name", "naics", "count_is"),
    [
        ("SAMPLE WORKERS LOCAL 503", "813000", "may be members, not staff"),
        ("EXAMPLE CITY POLICE RELIEF ASSN", "524210", "may be members, not staff"),
        ("SAMPLE MENTAL HEALTH ASSOCIATION", "624100", "floor"),
        ("EXAMPLE PEO LLC", "541990", "may include people who work for its clients"),
        ("EXAMPLE CREW LLC", "561300", "may include people who work for its clients"),
        ("EXAMPLE FOODS LLC", "311900", "floor"),
    ],
)
async def test_counts_that_are_not_staff_say_so(
    settings: Settings, name: str, naics: str, count_is: str
) -> None:
    files = _files([_plan(name, 700, naics=naics)])
    (row,) = (await _call(settings, files, PLANS, company=name)).data["employers"]
    assert row["count_is"] == count_is
    assert ("count_reason" in row) is (count_is != "floor")


async def test_an_initial_does_not_complete_a_company_name(settings: Settings) -> None:
    files = _files(small=[_plan("ROBI N. EXAMPLE PC", 5), _plan("ROBIN FOODS LLC", 9)])
    assert _names(await _call(settings, files, PLANS, company="Robin")) == ["ROBIN FOODS LLC"]


async def test_a_match_that_is_left_out_is_mentioned(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, company="Robin Sample")
    assert result.data["employers"] == []
    assert "1 more names that match read like a private person" in result.data["note"]
    assert "No filing" not in result.data["note"]


@pytest.mark.parametrize(
    ("typed", "asked"),
    [
        ("St. Helens", "SAINTHELENS"),
        ("Mt. Angel, Oregon", "MOUNTANGEL"),
        ("Milton-Freewater", "MILTONFREEWATER"),
        ("Bend, OR", "BEND"),
    ],
)
async def test_oregon_city_spellings(settings: Settings, typed: str, asked: str) -> None:
    seen: list[str] = []
    rows = [_employer("SAMPLE ROOFING INC", "50-99")]
    await _call(settings, _oregon(rows, GROUPS, seen), OREGON, city=typed)
    assert f"= '{asked}'" in seen[0]


async def test_a_city_in_another_state_is_refused(settings: Settings) -> None:
    for capability in (OREGON, NEW_YORK):
        with pytest.raises(ValidationError, match="only covers"):
            await _call(settings, _oregon([]), capability, city="Reno, NV")


async def test_oregon_says_when_it_does_not_know_a_city(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        whole = request.url.params["$query"].startswith("select count(*)")
        return httpx.Response(200, json=[{"n": "0"}] if whole else [])

    result = await _call(settings, handler, OREGON, city="Bnd")
    assert "no employer in a city spelled Bnd" in result.data["note"]


async def test_oregon_leaves_out_partners_in_their_own_names(settings: Settings) -> None:
    seen: list[str] = []
    couple = {"entity_code": "5", "employer_num": "77"}
    rows = [
        _employer("QELLIN SAMPLE & ZORVATH SAMPLE", "1-10", **couple),
        _employer("SAMPLE & EXAMPLE FARMS", "1-10", entity_code="5", employer_num="78"),
        _employer("THE SAMPLE FAMILY TRUST", "1-10", entity_code="C", employer_num="79"),
    ]
    groups = [{"ownership": "50", "entity_code": "5", "n": "3"}]
    result = await _call(settings, _oregon(rows, groups, seen), OREGON)
    assert result.data["total"] == 1
    assert result.data["left_out"]["people_who_employ_in_their_own_name"] == 2
    assert "employer_num not in ('77', '79')" in seen[-1]
    named = await _call(settings, _oregon(rows), OREGON, company="Sample")
    assert _names(named) == ["SAMPLE & EXAMPLE FARMS"]


async def test_new_york_narrows_the_query_to_the_company_and_city(settings: Settings) -> None:
    seen: list[str] = []
    weeks = [_week("Sample Paving, LLC", "21", 5, 40)]
    options = {"company": "Sample Paving", "city": "Albany, NY", "week_to": "2026-11-28"}
    await _call(settings, _payrolls(weeks, seen), NEW_YORK, **options)
    assert "like '%SAMPLE%'" in seen[0] and "like '%PAVING%'" in seen[0]
    assert "starts_with(upper(project_city), 'ALBANY,')" in seen[0]


async def test_x4_the_short_record_keeps_the_floor_or_the_range(settings: Settings) -> None:
    result = await _call(settings, _files(), PLANS, company="copper kettle mfg")
    assert result.primitives[0].summary == (
        "At least 180 active participants in the employer's largest benefit plan, as of 2025-12-31."
    )
    facts = {"count_from": 100, "count_to": 499, "counts": "employees", "as_of": "2026-11-01"}
    said = employer_registers._size_in_words
    assert said(facts) == "100 to 499 employees, as of 2026-11-01."
    assert said(facts | {"count_to": None}) == "100 or more employees, as of 2026-11-01."
    assert said({"count_reason": "The employer left the number blank."}) == (
        "The employer left the number blank."
    )


@pytest.mark.parametrize(
    ("options", "other"), [({}, 2024), ({"plan_year": 2025}, 2024), ({"plan_year": 2024}, 2025)]
)
async def test_a_missing_file_of_a_published_year_is_not_the_callers_fault(
    settings: Settings, options: dict[str, Any], other: int
) -> None:
    """X5. Nobody asked for the year, and the year that just failed is no advice."""

    def gone(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    with pytest.raises(UpstreamError, match=f"later, or set plan_year to {other}") as caught:
        await _call(settings, gone, PLANS, company="copper kettle mfg", **options)
    assert caught.value.retryable
    with pytest.raises(InvalidOptions, match="no files for plan year 2031. Try 2025"):
        await _call(settings, gone, PLANS, company="copper kettle mfg", plan_year=2031)
