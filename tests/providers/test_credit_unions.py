from __future__ import annotations

import csv
import io
import zipfile
from collections import Counter
from collections.abc import Sequence
from datetime import date
from itertools import count
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import credit_unions
from pergamon.providers.credit_unions import build_adapters

SEARCH, GET = "institutions.search", "institutions.get"
BRANCHES, CHANGES = "branches.search", "institutions.changes"
PATH = "/files/publications/analysis/call-report-data-"

# Where the NCUA keeps each account. The letters are those of its file names.
HOMES = {
    "": "007 010 018 025A 025B 031A 031B 041B 083 084 521 522 523 524 550 551 657 630 671 860C 880 "
    "902 908C 911",
    "A": "002 013 041A 063 076 115 117 131 210 230 250 260 270 280 290 350 370 385 396 397 460 "
    "564A 564B 618A 661A 779A 798A 997 998",
    "B": "068A 736 896 906C",
    "C": "566",
    "D": "566B 700 876 879A4 879A5 879B1 879B2 879B3 879B4 879B6 879B7 879C1 879C2 879C3 879C4 "
    "879D1 879D9 879G 879H 879T 879V 879W 887A 887B 887E 887F 887J 887M 887P 887R 887S 887U 887V "
    "887Z 891 PI0008 PI0009 PI0011 PI0012 PP0026 PP0028 PP0030 PP0032 PP0034 PP0035 PP0036 PP0058",
    "G": "658A 691L 851",
    "H": "397A 698A",
    "L": "386A 386B 400P 525 526 562A 563A 691C1 698C 703A 718A5",
    "P": "AS0009 AS0013",
    "S": "PG0001 PP0037 PP0038 PP0039 PP0040 PP0041 PP0042 PP0043 PP0044 PP0045 PP0046 PP0047 "
    "PP0048",
}
EXTRA = {
    "": ["UPDATE_DATE"],
    "D": "CEO CEO_F CEO_M President President_F President_M Preparer Preparer_F CertifiedBy "
    "CertifiedBy_F Phone Extension Fax BondProvider".split(),
    "S": "BoardMinorityStatus BoardAsianAmerican CurMemBlackAmerican FOMNativeAmerican".split(),
}
FOICU = (
    "CU_NUMBER CYCLE_DATE JOIN_NUMBER RSSD CU_TYPE CU_NAME CITY STATE CharterState STATE_CODE "
    "ZIP_CODE COUNTY_CODE CONG_DIST ATTENTION_OF STREET REGION YEAR_OPENED TOM_CODE LIMITED_INC "
    "ISSUE_DATE Peer_Group IsMDI INSURED_DATE AM_DateHeld"
).split()
NAMES = {"010": "TOTAL ASSETS", "083": "Number of current members", "PP0035": "Name of ATM network"}
BRANCH = (
    "CU_NUMBER CYCLE_DATE JOIN_NUMBER SiteId CU_NAME SiteName SiteTypeName MainOffice "
    "PhysicalAddressLine1 PhysicalAddressLine2 PhysicalAddressCity PhysicalAddressStateCode "
    "PhysicalAddressPostalCode PhysicalAddressCountyName2 PhysicalAddressCountry "
    "MailingAddressLine1 MailingAddressLine2 MailingAddressCity MailingAddressStateCode "
    "MailingAddressPostalCode PhoneNumber HoursOfOperation MemberServices ATM DriveThru "
    "Shrd_Serv_Cntr_Net"
).split()
ATM = [
    "PhysicalAddressCountyName" if column == "PhysicalAddressCountyName2" else column
    for column in BRANCH[:-1]
    if not column.startswith("Mailing")
]


def unit(join: int, charter: int, name: str, **facts: Any) -> dict[str, Any]:
    """One credit union. Accounts are given by code, such as A010 for account 010."""
    return {
        "CU_NUMBER": charter,
        "JOIN_NUMBER": join,
        "RSSD": f"90{join}",
        "CU_TYPE": "1",
        "CU_NAME": name,
        "CITY": "Waco",
        "STATE": "TX",
        "ZIP_CODE": "76701",
        "STREET": "1 Oak St",
        "LIMITED_INC": 0,
        "IsMDI": "False",
        "TOM_CODE": "36  ",
        "CEO": "Placeholder",
        "CEO_F": f"Pat{join}",
        "Phone": "2545550100",
        "A010": 1_000_000,
        "A018": 900_000,
        "A025B": 500_000,
        "A041B": 5_000,
        "A083": 1_000,
        "A564A": 3,
        "A564B": 1,
        "A566": 1,
        "A661A": 1_000,
        "A998": 1152,
        "A658A": 0,
        "APP0035": "",
        **facts,
    }


OAK_OLD = unit(2, 101, "OAK TREE", A010=1_000_000, A083=1_250)
OAK = unit(
    2,
    101,
    "OAK TREE",
    A010=1_100_000,
    A083=1_000,
    A891="http://WWW.OakTreeFCU.example",
    APP0035="CO-OP Network",
    APP0036="Shared Branching",
    BondProvider="Example Bonding",
    A566B=1,
    API0008=0,
    API0009=1,
)
FIR_OLD = unit(3, 201, "FIRST FIR TEACHERS", CITY="Dallas", CEO="Sample", A010=5_000_000)
FIR = unit(
    3,
    60201,
    "FIRST FIR TEACHERS",
    CU_TYPE="2",
    CITY="Dallas",
    CEO="Example",
    LIMITED_INC=1,
    IsMDI="True",
    A010=9_000_000,
    A025B=0,
    A041B=0,
    A083=4_000,
    A564A=40,
    A564B=10,
    A566=4,
    A658A=250_000,
    API0008=1,
    API0009=1,
)
ELM_OLD = unit(4, 301, "ELM CHURCH", STATE="OH", CITY="Dayton", CEO="O'Example")
ELM = unit(
    4,
    301,
    "ELMWOOD ST. MARY'S",
    STATE="OH",
    CITY="Colorado Spring",
    CEO="OExample-Smith",
    A010=700_000,
    A564A=0,
    A564B=0,
    A891="http://www.averyveryverylongname.ex",
    ZIP_CODE="80901",
)
GONE = unit(5, 401, "WILLOW", CITY="Waco", A010=3_000_000)
NEW = unit(6, 501, "PINE", STATE="CA", CITY="Fresno", CEO="Newperson", A010=10_000)


SITE_IDS = count(1000)
SYMITAR = {
    "company": "Jack Henry (Symitar)",
    "site_name": "Symitar Data Center",
    "city": "Monett",
    "state": "MO",
}


def branch(owner: dict[str, Any], site: str, street: str, **facts: Any) -> dict[str, Any]:
    return {
        **{key: owner[key] for key in ("CU_NUMBER", "JOIN_NUMBER", "CU_NAME")},
        "SiteId": next(SITE_IDS),
        "SiteName": site,
        "SiteTypeName": "Branch Office",
        "SiteFunctionName": "ATM",
        "MainOffice": "No",
        "PhysicalAddressLine1": street,
        "PhysicalAddressCity": "Waco",
        "PhysicalAddressStateCode": "TX",
        "PhysicalAddressPostalCode": "76701-1234",
        "PhysicalAddressCountyName2": "McLennan",
        "PhysicalAddressCountyName": "McLennan",
        "PhysicalAddressCountry": "United States",
        "PhoneNumber": "2545550111",
        "MemberServices": 1,
        "ATM": 1,
        "DriveThru": 0,
        "Shrd_Serv_Cntr_Net": 0,
        **facts,
    }


BRANCHES_OLD = [
    branch(OAK_OLD, "Main", "1 Oak St", MainOffice="Yes"),
    branch(FIR_OLD, "Shared desk", "9 Willow Rd"),
    branch(GONE, "Willow Main", "7 Willow Rd.", MainOffice="Yes"),
    branch(GONE, "Willow East", "8 Willow Rd"),
    branch(GONE, "Willow Desk", "9 Willow Rd"),
    branch(GONE, "Willow Mail", "P.O. Box 5"),
    branch(GONE, "FedComp", "6 Vendor Way", MemberServices=0),
    branch(OAK_OLD, "FedComp", "6 Vendor Way", MemberServices=0),
    branch(GONE, "Willow Head Office", "10 Willow Rd", MemberServices=0),
]
BRANCHES_NEW = [
    branch(OAK, "West", "3 West St", PhysicalAddressPostalCode="76799"),
    branch(
        OAK,
        "Main",
        "1 Oak St",
        MainOffice="Yes",
        MailingAddressLine1="PO Box 1",
        HoursOfOperation="9 to 5",
        DriveThru=1,
    ),
    branch(FIR, "Shared desk", "9 Willow Rd"),
    branch(FIR, "Old Willow", "7 WILLOW RD"),
    branch(FIR, "Old Willow Lobby", "7 Willow Rd"),
    branch(FIR, "Old Willow East", "8 Willow Rd"),
    branch(FIR, "Mail", "PO Box 5"),
    branch(FIR, "Operations", "10 Willow Rd", MemberServices=0),
    branch(
        ELM,
        "St. Mary's",
        "4 Elm St",
        PhysicalAddressCity="Dayton",
        PhysicalAddressStateCode="OH",
        PhysicalAddressCountyName2="Montgomery",
        PhysicalAddressPostalCode="45402",
    ),
    branch(
        OAK,
        "Symitar Data Center",
        "2 Vault Rd",
        PhysicalAddressCity="Monett",
        PhysicalAddressStateCode="MO",
        PhysicalAddressCountyName2="Barry",
        PhysicalAddressPostalCode="65708",
        MemberServices=0,
    ),
    # Another credit union uses the same vendor as one that is gone. That is no merger.
    branch(ELM, "FEDCOMP, INC.", "6 Vendor Way", MemberServices=0),
    branch(ELM, "Vital Records", "7 Vault Rd", MemberServices=0),
]


def table(columns: list[str], rows: list[dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, columns, extrasaction="ignore", restval="")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


TRADE_NAMES = [
    {"CU_NUMBER": 101, "JoinNumber": 2, "TradeName": "TimberFed"},
    {"CU_NUMBER": 101, "JoinNumber": 2, "TradeName": "none"},
]


def archive(
    units: list[dict[str, Any]],
    branches: list[dict[str, Any]],
    *,
    old_style: bool = False,
    drop: str = "",
    only: str | None = None,
    trade_names: Sequence[dict[str, Any]] = (),
) -> bytes:
    foicu = [c for c in FOICU if not (old_style and c in ("IsMDI", "CharterState"))]
    files = {"FOICU": table(foicu, units)}
    for letter, codes in HOMES.items():
        kept = [f"ACCT_{code}" for code in codes.split() if code != drop]
        columns = ["CU_NUMBER", "CYCLE_DATE", "JOIN_NUMBER", *EXTRA.get(letter, []), *kept]
        rows = [
            u | {f"ACCT_{key[1:]}": value for key, value in u.items() if key.startswith("A")}
            for u in units
            if only is None or letter != only
        ]
        files[f"FS220{letter}"] = table(columns, rows)
    files["Credit Union Branch Information"] = table(BRANCH, branches)
    files["ATM Locations"] = table(ATM, branches[:2])
    trade = ["CU_NUMBER", "CycleDate", "JoinNumber", "TradeName"]
    files["TradeNames"] = table(trade, [*TRADE_NAMES, *trade_names])
    described = [
        {"Account": f"Acct_{code}", "AcctName": NAMES.get(code, f"Name of {code}")}
        for codes in HOMES.values()
        for code in codes.split()
    ]
    files["AcctDesc"] = table(["Account", "AcctName"], described)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as packed:
        for name, text in files.items():
            member = name.lower() if old_style else name
            packed.writestr(f"{member}.txt", text.encode("cp1252"))
    return out.getvalue()


OLD_UNITS, UNITS = [OAK_OLD, FIR_OLD, ELM_OLD, GONE], [OAK, FIR, ELM, NEW]
FILES = {
    "2026-09": archive(UNITS, BRANCHES_NEW),
    "2026-06": archive([OAK, FIR, ELM], BRANCHES_NEW),
    "2025-09": archive(OLD_UNITS, BRANCHES_OLD, old_style=True),
}


class Site:
    def __init__(self, **changed: bytes | int | None) -> None:
        self.files: dict[str, bytes | int | None] = dict(FILES)
        self.files |= {key.removeprefix("q").replace("_", "-"): v for key, v in changed.items()}
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "ncua.gov"
        quarter = request.url.path.removeprefix(PATH).removesuffix(".zip")
        self.requests.append(quarter)
        body = self.files.get(quarter)
        if body is None or isinstance(body, int):
            return httpx.Response(body or 404, text="Page not found")
        modified = {"last-modified": "Fri, 11 Dec 2026 19:34:15 GMT"}
        return httpx.Response(200, content=body, headers=modified)


@pytest.fixture(autouse=True)
def _day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credit_unions, "_today", lambda: date(2027, 1, 4))


async def ask(settings: Settings, capability: str, site: Site | None = None, **options: Any) -> Any:
    transport = httpx.MockTransport(site or Site())
    http = HttpGateway(settings, transport=transport, resolve_dns=False)
    try:
        return await call_adapter(build_adapters(settings, http)[0], capability, options)
    finally:
        await http.close()


async def found(settings: Settings, **options: Any) -> list[int]:
    result = await ask(settings, SEARCH, **options)
    assert result.data["total"] == result.page.total
    return [row["charter_number"] for row in result.data["institutions"]]


async def test_search_returns_the_newest_facts_with_growth(settings: Settings) -> None:
    site = Site()
    result = await ask(settings, SEARCH, site, name="oak tree")
    # The quarter that has just ended is not posted yet.
    assert site.requests == ["2026-12", "2026-09", "2025-09"]
    row = result.data["institutions"][0]
    assert row == {
        "charter_number": 101,
        "name": "OAK TREE",
        "trade_names": ["TimberFed"],
        "charter_type": "federal",
        "street": "1 Oak St",
        "city": "Waco",
        "state": "TX",
        "zip": "76701",
        "phone": "254-555-0100",
        "website": "http://www.oaktreefcu.example",
        "web_page": None,
        "website_as_published": None,
        "website_note": None,
        "chief_executive": "Pat2 Placeholder",
        "contact_note": None,
        "year_opened": None,
        "low_income": False,
        "minority_institution": False,
        "plans_new_or_bigger_branch": True,
        "rssd_id": "902",
        "ncua_join_number": 2,
        "total_assets_usd": 1_100_000,
        "deposits_usd": 900_000,
        "loans_usd": 500_000,
        "members": 1_000,
        "employees_full_time": 3,
        "employees_part_time": 1,
        "branches": 1,
        "net_worth_ratio_percent": 11.52,
        "delinquency_percent": 1.0,
        "net_income_year_to_date_usd": 1_000,
        "asset_growth_percent": 10.0,
        "member_growth_percent": -20.0,
        "loan_growth_percent": 0.0,
        "deposit_growth_percent": 0.0,
        "equity_gained_from_mergers_usd": None,
        "atm_network": "CO-OP Network",
        "shared_branch_network": "Shared Branching",
        "bond_insurer": "Example Bonding",
        "extra_deposit_insurer": None,
        "vendor_sites": [SYMITAR],
    }
    assert result.data["report_date"] == "2026-09-30"
    assert result.data["growth_since"] == "2025-09-30"
    assert result.data["file_posted"] == "2026-12-11"
    assert "personal" in result.data["note"]
    base = f"https://ncua.gov{PATH}"
    assert result.source_urls == [f"{base}2026-09.zip", f"{base}2025-09.zip"]
    primitive = result.primitives[0]
    assert primitive.identifiers == {"ncua_charter": "101", "rssd_id": "902"}
    assert primitive.location == "Waco, TX"


async def test_search_default_order_is_by_size_and_pages(settings: Settings) -> None:
    assert await found(settings) == [60201, 101, 301, 501]
    first = await ask(settings, SEARCH, limit=3)
    assert (first.data["count"], first.data["total"], first.page.next_cursor) == (3, 4, "3")
    full = await ask(settings, SEARCH, limit=4)
    assert full.page.next_cursor is None
    last = await ask(settings, SEARCH, limit=3, offset=3)
    assert last.page.next_cursor is None
    assert [row["charter_number"] for row in last.data["institutions"]] == [501]
    beyond = await ask(settings, SEARCH, offset=9)
    assert beyond.data["note"].startswith("Only 4 credit unions fit, fewer than the offset.")


@pytest.mark.parametrize(
    ("options", "charters"),
    [
        ({"state": "Ohio"}, [301]),
        ({"state": "tx", "city": "WACO"}, [101]),
        ({"city": "Waco, TX"}, [101]),
        ({"city": "Colorado Springs"}, [301]),
        ({"city": "Dallasville"}, []),
        ({"zip": "809"}, [301]),
        ({"zip": "80901-1111"}, [301]),
        ({"charter_type": "state_insured"}, [60201]),
        ({"min_assets_usd": 1_100_000}, [60201, 101]),
        ({"max_assets_usd": 1_100_000, "min_assets_usd": 700_000}, [101, 301]),
        ({"min_members": 1_001}, [60201]),
        ({"max_members": 1_000}, [101, 301, 501]),
        ({"min_employees": 50}, [60201]),
        ({"max_employees": 0}, [301]),
        ({"min_branches": 2}, [60201]),
        ({"max_branches": 1}, [101, 301, 501]),
        ({"min_asset_growth_percent": 10}, [60201, 101]),
        ({"max_asset_growth_percent": 0}, [301]),
        ({"max_member_growth_percent": -20}, [101]),
        ({"min_member_growth_percent": 0}, [60201, 301]),
        ({"offers": ["online_banking"]}, [60201, 101]),
        ({"offers": ["online_banking"], "lacks": ["mobile_app"]}, [101]),
        ({"vendor": "coop"}, [101]),
        ({"vendor": "example bonding"}, [101]),
        ({"vendor": "Jack Henry"}, [101]),
        ({"vendor": "symitar"}, [101]),
        ({"vendor": "Fed Comp"}, [301]),
        # A short name must be a whole word. NA is also a part of names.
        ({"vendor": "N/A"}, []),
        ({"vendor": "bon"}, []),
        ({"adding_branches": True}, [101]),
        ({"low_income": True}, [60201]),
        ({"minority_institution": False}, [101, 301, 501]),
        ({"sort_by": "members", "sort_order": "asc"}, [301, 101, 501, 60201]),
        ({"sort_by": "employees"}, [60201, 101, 501, 301]),
        # No growth is known for the newest one, so it comes last in both orders.
        ({"sort_by": "asset_growth"}, [60201, 101, 301, 501]),
        ({"sort_by": "asset_growth", "sort_order": "asc"}, [301, 101, 60201, 501]),
        ({"sort_by": "loans", "state": "TX"}, [101, 60201]),
        # One without loans has no share of late loans.
        ({"sort_by": "delinquency", "min_assets_usd": 1_000_000}, [101, 60201]),
    ],
)
async def test_search_filters(
    settings: Settings, options: dict[str, Any], charters: list[int]
) -> None:
    assert await found(settings, **options) == charters


@pytest.mark.parametrize(
    ("name", "charters"),
    [
        ("Oak Tree Federal Credit Union", [101]),
        ("oaktree", [101]),
        ("Timber Fed", [101]),
        ("tree oak", [101]),
        ("oaktreefcu", [101]),
        ("1st fir", [60201]),
        ("First Fir Teacher", [60201]),
        ("Fir Teachers of Dallas, Texas", [60201]),
        ("Saint Marys", [301]),
        ("ELM WOOD", [301]),
        ("wood", []),
        ("Dallas", []),
        ("fi", []),
        ("oak pine", []),
    ],
)
async def test_names_match_however_they_are_spelled(
    settings: Settings, name: str, charters: list[int]
) -> None:
    assert await found(settings, name=name) == charters


async def test_the_best_name_comes_first(settings: Settings) -> None:
    site = Site(q2026_09=archive([*UNITS, unit(9, 901, "FIR", A010=5)], BRANCHES_NEW))
    result = await ask(settings, SEARCH, site, name="fir")
    assert [row["charter_number"] for row in result.data["institutions"]] == [901, 60201]
    result = await ask(settings, SEARCH, site, name="fir", sort_by="assets")
    assert [row["charter_number"] for row in result.data["institutions"]] == [60201, 901]


TWO_NAMES = [
    unit(20, 2001, "S E C U", STATE="IA", CITY="Keokuk", A010=2_000),
    unit(21, 2002, "BIG STATE EMPLOYEES", STATE="NC", CITY="Cary", A010=60_000_000),
    unit(22, 2003, "SECURITY", A010=70_000_000),
    unit(23, 2004, "A+", CITY="Austin", A010=9_000, A891="https://www.aplusfcu.example"),
    unit(24, 2005, "ARBOR", A010=8_000),
    unit(25, 2006, "A T & T EMPLOYEES", A010=7_000),
    unit(26, 2007, "UNION", A010=6_000),
    unit(27, 2008, "PLUS", A010=5_000),
    unit(28, 2009, "DESERT FIRST", A010=4_000, A891="www.dfcu.example"),
    unit(29, 2010, "DFCU FINANCIAL", A010=90_000),
    unit(30, 2011, "NAVY FEDERAL CREDIT UNION", A010=80_000),
    unit(31, 2012, "CREDIT UNION OF ASPEN", A010=3_000),
    unit(32, 2013, "ASPEN VALLEY", A010=3_500, A891="www.aspencu.example"),
    unit(33, 2014, "DFCUX", A010=3_600),
]
NAMESAKES = archive(
    TWO_NAMES,
    [branch(unit, "Main", "1 Main St") for unit in TWO_NAMES],
    trade_names=[{"JoinNumber": 21, "TradeName": "SECU"}],
)


@pytest.mark.parametrize(
    ("name", "best"),
    [
        # A small official name does not hide a large trade name.
        ("SECU", [2002, 2001]),
        ("A+ FCU", [2004]),
        ("A+ Federal Credit Union", [2004]),
        # Its web address has this name, and it is larger than the one called Plus.
        ("A Plus FCU", [2004, 2008]),
        ("AT&T", [2006]),
        ("AT&T Employees", [2006]),
        ("Union FCU", [2007]),
        ("Union Federal Credit Union", [2007]),
        # A web address does not hide a name with the same word in it.
        ("DFCU", [2010, 2009]),
        ("navy fed", [2011]),
        ("NavyFed", [2011]),
        ("Navy Federal", [2011]),
        ("Aspen", [2013, 2012]),
        ("Credit Union of Aspen", [2013, 2012]),
    ],
)
async def test_no_namesake_is_hidden(settings: Settings, name: str, best: list[int]) -> None:
    site = Site(q2026_09=NAMESAKES)
    result = await ask(settings, SEARCH, site, name=name)
    first = [row["charter_number"] for row in result.data["institutions"]]
    assert first[: len(best)] == best
    branches = await ask(settings, BRANCHES, site, credit_union=name)
    assert [row["charter_number"] for row in branches.data["branches"]] == best
    assert (f"The name fits {len(best)} credit" in branches.data["note"]) is (len(best) > 1)
    if len(best) == 1:
        one = await ask(settings, GET, site, name=name, trend_points=1)
        assert one.data["institution"]["charter_number"] == best[0]
    else:
        listed = ".*".join(f"charter {charter}" for charter in best)
        with pytest.raises(InvalidOptions, match=f"{len(best)} credit unions fit.*{listed}"):
            await ask(settings, GET, site, name=name)


async def test_every_order_uses_its_own_number(settings: Settings) -> None:
    # Each field has its largest value at another credit union.
    codes = {
        "assets": "010",
        "loans": "025B",
        "deposits": "018",
        "members": "083",
        "branches": "566",
        "employees": "564A",
        "net_income": "661A",
        "net_worth_ratio": "998",
        "delinquency": "041B",
    }
    grown = {"asset_growth": "010", "member_growth": "083", "loan_growth": "025B"}
    level = {f"A{code}": 1_000 for code in codes.values()}
    old = [unit(50 + n, 5000 + n, f"UNIT {n}", **level) for n in range(12)]
    new = [dict(row) for row in old]
    for n, code in enumerate(codes.values()):
        new[n][f"A{code}"] = 9_000
    # Growth is largest where the year before was smallest.
    for n, code in enumerate(grown.values(), start=9):
        old[n][f"A{code}"] = 10
    site = Site(q2026_09=archive(new, []), q2025_09=archive(old, []))
    for n, sort in enumerate((*codes, *grown)):
        result = await ask(settings, SEARCH, site, sort_by=sort)
        assert result.data["institutions"][0]["charter_number"] == 5000 + n, sort


async def test_placeholders_are_no_facts(settings: Settings) -> None:
    odd = unit(
        40,
        4001,
        "PLACEHOLDER",
        CU_TYPE="3",
        YEAR_OPENED=0,
        ISSUE_DATE="1/1/1900 0:00:00",
        INSURED_DATE="1/1/1900 0:00:00",
        A891="http://www.placeholdercreditunionxx",
    )
    site = Site(q2026_09=archive([odd], []))
    uninsured = await ask(settings, SEARCH, site, charter_type="state_not_federally_insured")
    assert uninsured.data["total"] == 1
    assert not (await ask(settings, SEARCH, site, charter_type="state_insured")).data["total"]
    result = await ask(settings, GET, site, name="placeholder", trend_points=1)
    facts = result.data["institution"]
    assert facts["charter_type"] == "state_not_federally_insured"
    assert facts["year_opened"] is None
    assert facts["registration"]["charter_date"] is None
    assert facts["registration"]["insured_since"] is None
    # The NCUA cut this address off, so it is shown and is not a link.
    assert facts["website"] is None
    assert facts["website_as_published"] == "http://www.placeholdercreditunionxx"
    whole = unit(41, 4002, "WHOLE", A891="http://www.wholeaddresscreditun.com")
    row = (await ask(settings, SEARCH, Site(q2026_09=archive([whole], [])))).data["institutions"][0]
    assert (row["website"], row["website_as_published"]) == (whole["A891"], None)


async def test_x1_a_page_on_another_site_is_no_website_of_a_credit_union(
    settings: Settings,
) -> None:
    both = "facebook.com/samplecu www.sample.example"
    printed = ("www.facebook.com/placeholdercu", both, "n.a.", "desk@other.example")
    units = [unit(40 + n, 4001 + n, f"PLACE{n}", A891=text) for n, text in enumerate(printed)]
    site = Site(q2026_09=archive(units, []))
    found = {}
    for n in range(4):
        result = await ask(settings, GET, site, charter_number=4001 + n, trend_points=1)
        one = result.data["institution"]
        assert result.primitives[0].website == one["website"]
        found[n] = (one["website"], one["web_page"], one["website_as_published"])
    assert found == {
        0: (None, "https://www.facebook.com/placeholdercu", None),
        1: ("https://www.sample.example", None, both),
        2: (None, None, None),
        3: (None, None, "desk@other.example"),
    }
    result = await ask(settings, GET, site, website="sample.example", trend_points=1)
    assert result.data["institution"]["charter_number"] == 4002


async def test_get_shows_the_sites_of_vendors(settings: Settings) -> None:
    result = await ask(settings, GET, charter_number=101, trend_points=1)
    assert result.data["institution"]["technology_and_partners"]["vendor_sites"] == [SYMITAR]
    assert "a clue and no proof" in result.data["note"]
    assert "a clue and no proof" in (await ask(settings, SEARCH, vendor="symitar")).data["note"]


@pytest.mark.parametrize(
    ("site", "company"),
    [
        ("FI-SERV / PORTICO", "Fiserv"),
        ("INTGERSYS", "Fiserv"),
        ("Cu*Answers", "CU*Answers"),
        ("Vital Records Center - CMC Flex", "Computer Marketing Corporation (CMC Flex)"),
        ("Total 1 Services", "Total One"),
        ("Bradford-Scott Data Corp.", "Sharetec (Bradford-Scott)"),
        ("Miami", None),
        ("Eddy Federal CU South", None),
        ("Ruston Centric Center", None),
        ("Share Advantage", None),
        ("Vital Records", None),
    ],
)
async def test_vendor_names(settings: Settings, site: str, company: str | None) -> None:
    file = archive([OAK], [branch(OAK, site, "1 Oak St", MemberServices=0)])
    result = await ask(settings, SEARCH, Site(q2026_09=file))
    sites = result.data["institutions"][0]["vendor_sites"]
    assert [row["company"] for row in sites] == ([company] if company else [])


async def test_an_empty_search_says_which_filter_left_nothing(settings: Settings) -> None:
    result = await ask(settings, SEARCH, state="TX", min_members=9_000, name="Oak Trea")
    assert result.data["institutions"] == []
    assert result.data["left_after_each_filter"] == {"state": 2, "name": 0, "members": 0}
    assert result.data["note"].startswith("No credit union passes the name filter")
    assert "OAK TREE (TX, charter 101)" in result.data["note"]


async def test_growth_shows_a_merger_and_a_missing_year(settings: Settings) -> None:
    result = await ask(settings, SEARCH, sort_by="asset_growth")
    rows = result.data["institutions"]
    assert rows[0]["asset_growth_percent"] == 80.0
    assert rows[0]["equity_gained_from_mergers_usd"] == 250_000
    assert "come from a merger" in result.data["note"]
    assert rows[-1]["asset_growth_percent"] is None
    assert rows[2]["contact_note"].startswith("This credit union reports no paid staff")
    assert rows[2]["website_note"].startswith("The NCUA keeps 35 characters")
    without = await ask(settings, SEARCH, Site(q2025_09=None), state="OH")
    assert without.data["institutions"][0]["asset_growth_percent"] is None
    assert "growth is missing" in without.data["note"]
    for options in ({"sort_by": "loan_growth"}, {"min_asset_growth_percent": 1}):
        with pytest.raises(UpstreamError):
            await ask(settings, SEARCH, Site(q2025_09=None), **options)


# Every number is different, so that no field can hold the value of another.
CODES = " ".join(HOMES[letter] for letter in ("", "A", "B", "C", "G", "H", "L", "P")).split()
VALUES = {code: 1_000 + index for index, code in enumerate(CODES)}
FULL = unit(
    7,
    701,
    "CEDAR",
    **{f"A{code}": value for code, value in VALUES.items()},
    **{f"A{code}": 1 for code in HOMES["S"].split()[1:]},
)
FULL |= {
    "CEO_M": "Q",
    "President": "Chairperson",
    "President_F": "Sam",
    "Preparer": "Writer",
    "Preparer_F": "Alex",
    "Extension": "12",
    "Fax": "2545550199",
    "CharterState": "TX",
    "STATE_CODE": 6,
    "COUNTY_CODE": 37,
    "CONG_DIST": 4,
    "REGION": "3 ",
    "YEAR_OPENED": 1934,
    "ATTENTION_OF": " ",
    "ISSUE_DATE": "1/2/1934 0:00:00",
    "INSURED_DATE": "10/29/1971 0:00:00",
    "AM_DateHeld": "3/26/2026 5:00:00 AM",
    "UPDATE_DATE": "10/28/2026 10:43:06 PM",
    "BoardAsianAmerican": 1,
    "CurMemBlackAmerican": 1,
    "FOMNativeAmerican": 1,
    "A063": "92026",
    "A076": "3",
    "A700": "Well Capitalized",
    "A876": "",
    "A887Z": "Text alerts",
    "A896": 1,
    "APG0001": "LEI123",
    "APP0038": 0,
    "A891": "www.cedar.example/home and http://other.example",
}
FULL |= {
    f"A{code}": 1 for code in HOMES["D"].split() if code[:3] in ("879", "887") and code != "887Z"
}
FULL |= {"A887V": 0, "A879G": ""}


async def cedar(settings: Settings, **options: Any) -> Any:
    site = Site(q2026_09=archive([*UNITS, FULL], BRANCHES_NEW))
    return await ask(settings, GET, site, name="cedar", trend_points=1, **options)


async def test_get_puts_every_account_in_its_field(settings: Settings) -> None:
    facts = (await cedar(settings)).data["institution"]
    expected = {
        "size": "total_assets_usd 010 deposits_usd 018 loans_usd 025B members 083 "
        "potential_members 084 deposit_accounts 460 loan_count 025A employees_full_time 564A "
        "employees_part_time 564B branches 566 net_worth_usd 997 borrowings_usd 860C "
        "cash_and_deposits_elsewhere_usd AS0009 investment_securities_usd AS0013 "
        "land_and_building_usd 007",
        "income_year_to_date": "interest_income_usd 115 non_interest_income_usd 117 "
        "fee_income_usd 131 interest_expense_usd 350 operating_expense_usd 671 net_income_usd 661A",
        "spending_year_to_date": "pay_and_benefits_usd 210 office_operations_usd 260 "
        "office_occupancy_usd 250 advertising_and_promotion_usd 270 "
        "professional_and_outside_services_usd 290 loan_servicing_usd 280 "
        "travel_and_conferences_usd 230",
        "loan_mix": "new_vehicle_usd 385 used_vehicle_usd 370 first_mortgage_usd 703A "
        "second_mortgage_and_home_equity_usd 386A other_real_estate_usd 386B "
        "commercial_real_estate_usd 718A5 other_commercial_usd 400P credit_card_usd 396 "
        "other_unsecured_usd 397 payday_alternative_usd 397A private_student_usd 698A "
        "other_secured_usd 698C leases_usd 002",
        "lending": "loans_granted_year_to_date 031A loans_granted_year_to_date_usd 031B "
        "indirect_loans_usd 618A mortgages_sold_year_to_date_usd 736 "
        "mortgages_serviced_for_others_usd 779A participation_loans_bought_usd 691L "
        "sba_commercial_loans_usd 691C1",
        "deposit_mix": "checking_usd 902 regular_savings_usd 657 money_market_usd 911 "
        "certificates_usd 908C retirement_accounts_usd 906C other_shares_usd 630 "
        "non_member_deposits_usd 880",
        "loan_health": "delinquent_loans_usd 041B delinquent_loan_count 041A "
        "charged_off_year_to_date_usd 550 recovered_year_to_date_usd 551 "
        "repossessed_assets_usd 798A uninsured_deposits_usd 068A",
    }
    for group, text in expected.items():
        words = text.split()
        for name, code in zip(words[::2], words[1::2], strict=True):
            assert facts[group][name] == VALUES[code], name
    assert facts["income_year_to_date"]["total_income_usd"] == VALUES["115"] + VALUES["117"]
    assert facts["loan_health"]["net_worth_ratio_percent"] == VALUES["998"] / 100
    assert facts["loan_health"]["net_worth_class"] == "Well Capitalized"
    late = 100 * VALUES["041B"] / VALUES["025B"]
    assert facts["loan_health"]["delinquency_percent"] == round(late, 2)
    share = 100 * VALUES["385"] / VALUES["025B"]
    assert facts["loan_mix_percent"]["new_vehicle"] == round(share, 1)
    rates = "credit_card 521 other_unsecured 522 new_vehicle 523 used_vehicle 524 first_mortgage "
    rates += "563A second_mortgage_and_home_equity 562A commercial_real_estate 525 "
    words = (rates + "other_commercial 526").split()
    assert facts["loan_rates_percent"] == {
        name: VALUES[code] / 100 for name, code in zip(words[::2], words[1::2], strict=True)
    }


async def test_get_reads_people_services_and_registration(settings: Settings) -> None:
    result = await cedar(settings)
    facts = result.data["institution"]
    assert facts["people"] == [
        {"role": "Manager or chief executive", "name": "Pat7 Q Placeholder"},
        {"role": "Chair of the board", "name": "Sam Chairperson"},
        {"role": "Prepared the call report", "name": "Alex Writer"},
    ]
    assert "personal data" in result.data["people_note"]
    assert facts["phone"] == "254-555-0100 ext. 12"
    assert facts["website"] == "https://www.cedar.example/home"
    assert "e_statements" in facts["services_offered"]
    assert "mobile_payments" in facts["services_not_offered"]
    # An empty cell is neither a yes nor a no.
    offered = facts["services_offered"] + facts["services_not_offered"]
    assert "mortgage_processing" not in offered
    technology = facts["technology_and_partners"]
    assert technology["vendor_sites"] == []
    assert "data_processing_system" not in technology
    assert technology["other_online_services"] == "Text alerts"
    assert technology["federal_home_loan_bank_member"] is True
    assert technology["invested_in_service_organizations_usd"] == VALUES["851"]
    assert technology["atm_network"] is None
    assert technology["fintech_companies_used_for"][0] == "mortgage_lending"
    assert len(technology["fintech_companies_used_for"]) == 10
    assert facts["minority_groups"] == {
        "board": ["Asian American"],
        "current_members": ["Black American"],
        "people_who_can_join": ["Native American"],
    }
    assert facts["registration"] == {
        "attention_of": None,
        "fax": "254-555-0199",
        "charter_state": "TX",
        "county_fips": "06037",
        "congressional_district": 4,
        "ncua_region": 3,
        "membership_type_code": "36",
        "charter_date": "1934-01-02",
        "insured_since": "1971-10-29",
        "annual_meeting_date": "2026-03-26",
        "last_audit_month": "2026-09",
        "legal_entity_identifier": "LEI123",
        "report_filed": "2026-10-28",
    }
    assert "has no field for the core banking system" in result.data["note"]
    assert "all_accounts" not in result.data
    kinds = [(p.kind, p.title) for p in result.primitives]
    assert kinds[1] == ("person", "Pat7 Q Placeholder, Manager or chief executive of CEDAR")
    assert len(kinds) == 3


async def test_get_adds_every_filled_account_when_asked(settings: Settings) -> None:
    accounts = (await cedar(settings, include_all_accounts=True)).data["all_accounts"]
    assert {"code": "010", "account": "TOTAL ASSETS", "value": VALUES["010"]} in accounts
    assert {"code": "887Z", "account": "Name of 887Z", "value": "Text alerts"} in accounts
    # Zeros and empty cells are left out.
    assert not {"876", "887V"} & {account["code"] for account in accounts}


async def test_get_trend_follows_a_changed_charter(settings: Settings) -> None:
    site = Site()
    result = await ask(settings, GET, site, charter_number=60201)
    assert Counter(site.requests) == Counter(
        ["2026-12", "2026-09", "2026-06", "2026-03", "2025-12", "2025-09"]
    )
    trend = result.data["trend"]
    assert [point["report_date"] for point in trend] == ["2026-09-30", "2026-06-30", "2025-09-30"]
    assert [point["total_assets_usd"] for point in trend] == [9_000_000, 9_000_000, 5_000_000]
    assert result.data["change_from_a_year_ago"]["asset_growth_percent"] == 80.0
    assert "could not be read: 2025-12, 2026-03." in result.data["note"]
    assert len(result.source_urls) == 3
    # The old charter number still leads to it.
    old = await ask(settings, GET, charter_number=201, trend_points=1)
    assert old.data["institution"]["charter_number"] == 60201
    assert "It had charter 201" in old.data["note"]


async def test_get_yearly_trend_stops_where_the_files_start(settings: Settings) -> None:
    site = Site()
    result = await ask(settings, GET, site, name="pine", trend_step="year", trend_points=12)
    assert min(site.requests) == "2016-09"
    assert [point["report_date"] for point in result.data["trend"]] == ["2026-09-30"]
    assert "start with 2016-03, so the trend is shorter" in result.data["note"]
    assert "It is not in every file of the trend" in result.data["note"]


@pytest.mark.parametrize(
    "website",
    [
        "https://www.OakTreeFCU.example/about",
        "oaktreefcu.example",
        "desk@oaktreefcu.example",
        "averyveryverylongname.example",
    ],
)
async def test_get_by_website(settings: Settings, website: str) -> None:
    result = await ask(settings, GET, website=website, trend_points=1)
    wanted = 301 if website.startswith("avery") else 101
    assert result.data["institution"]["charter_number"] == wanted


async def test_get_says_why_it_found_nothing_or_too_much(settings: Settings) -> None:
    with pytest.raises(ResourceNotFound, match="Names that look close: OAK TREE"):
        await ask(settings, GET, name="Oak Trea")
    with pytest.raises(ResourceNotFound, match=r"WILLOW in TX, was in the file for 2025-09"):
        await ask(settings, GET, charter_number=401)
    with pytest.raises(ResourceNotFound, match="No credit union has charter 99"):
        await ask(settings, GET, charter_number=99)
    with pytest.raises(ResourceNotFound, match=r"website nobody\.example"):
        await ask(settings, GET, website="nobody.example")
    twins = [*UNITS, unit(8, 801, "OAK TREE", STATE="GA", CITY="Macon", A010=2)]
    site = Site(q2026_09=archive(twins, BRANCHES_NEW))
    with pytest.raises(InvalidOptions, match=r"2 credit unions fit.*charter 101.*charter 801"):
        await ask(settings, GET, site, name="Oak Tree")
    one = await ask(settings, GET, site, name="Oak Tree", state="Georgia", trend_points=1)
    assert one.data["institution"]["charter_number"] == 801


async def test_branches_of_one_credit_union(settings: Settings) -> None:
    result = await ask(settings, BRANCHES, credit_union="TimberFed")
    assert result.data["total"] == 2
    main, west = result.data["branches"]
    assert main == {
        "charter_number": 101,
        "credit_union": "OAK TREE",
        "site_id": BRANCHES_NEW[1]["SiteId"],
        "name": "Main",
        "type": "Branch Office",
        "street": "1 Oak St",
        "street_2": None,
        "city": "Waco",
        "state": "TX",
        "zip": "76701-1234",
        "county": "McLennan",
        "country": "United States",
        "main_office": True,
        "phone": "254-555-0111",
        "hours": "9 to 5",
        "member_services": True,
        "atm": True,
        "drive_through": True,
        "in_shared_branch_network": False,
        "mailing_address": {
            "street": "PO Box 1",
            "street_2": None,
            "city": None,
            "state": None,
            "zip": None,
        },
    }
    assert west["mailing_address"] is None
    assert result.primitives[0].address == "1 Oak St, Waco, TX, 76701-1234"
    assert result.data["report_date"] == "2026-09-30"


@pytest.mark.parametrize(
    ("options", "total"),
    [
        ({"charter_number": 60201}, 5),
        ({"charter_number": 201}, 5),
        ({"charter_number": 101, "credit_union": "oak tree"}, 2),
        ({"city": "waco", "state": "Texas"}, 7),
        ({"county": "Mc Lennan County"}, 7),
        ({"zip": "76701"}, 6),
        ({"state": "OH"}, 1),
        ({"county": "McLennan", "place_type": "atm"}, 2),
        ({"county": "McLennan County, TX"}, 7),
        ({"county": "McLennan Co"}, 7),
        ({"city": "Waco TX"}, 7),
        ({"state": "OH", "city": "Waco"}, 0),
        ({"city": "Monett", "state": "MO"}, 0),
        ({"city": "Monett", "place_type": "other_site"}, 1),
        ({"charter_number": 301, "place_type": "other_site"}, 2),
    ],
)
async def test_branch_filters(settings: Settings, options: dict[str, Any], total: int) -> None:
    result = await ask(settings, BRANCHES, **options)
    assert (result.data["total"], len(result.data["branches"])) == (total, total)
    if options.get("place_type") == "atm":
        assert "phone" not in result.data["branches"][0]
        assert "ATMs of other owners" in result.data["note"]
    if not total:
        label = "place_type" if options["city"] == "Monett" else "city"
        start = f"No credit union reports a branch that passes the {label} filter"
        assert result.data["note"].startswith(start)


async def test_branches_in_a_place_start_with_the_largest(settings: Settings) -> None:
    result = await ask(settings, BRANCHES, state="TX", limit=6)
    assert [row["charter_number"] for row in result.data["branches"]] == [60201] * 5 + [101]
    assert result.data["most_places_by_credit_union"] == [
        {"credit_union": "FIRST FIR TEACHERS", "charter_number": 60201, "places": 5},
        {"credit_union": "OAK TREE", "charter_number": 101, "places": 2},
    ]
    assert result.page.next_cursor == "6"
    with pytest.raises(ResourceNotFound, match="No credit union fits the name zzz"):
        await ask(settings, BRANCHES, credit_union="zzz")


async def test_branches_say_what_they_leave_out(settings: Settings) -> None:
    result = await ask(settings, BRANCHES, credit_union="oak tree")
    assert "they serve no members: 1." in result.data["note"]
    assert result.data["left_after_each_filter"] == {"credit_union": 3, "place_type": 2}
    assert result.data["most_places_by_credit_union"][0]["places"] == 2
    other = await ask(settings, BRANCHES, credit_union="oak tree", place_type="other_site")
    assert [row["name"] for row in other.data["branches"]] == ["Symitar Data Center"]
    assert "members are not served" in other.data["note"]
    atm = await ask(settings, BRANCHES, credit_union="oak tree", place_type="atm")
    assert "left out" not in atm.data["note"]


async def test_a_place_keeps_its_id(settings: Settings) -> None:
    async def ids(**options: Any) -> list[str]:
        return [place.id for place in (await ask(settings, BRANCHES, **options)).primitives]

    whole = await ids(charter_number=101)
    west = BRANCHES_NEW[0]["SiteId"]
    assert whole[1] == f"ncua-credit-unions:101:branch:{west}"
    assert await ids(charter_number=101, zip="76799") == whole[1:]
    assert await ids(charter_number=101, limit=1, offset=1) == whole[1:]
    assert not set(whole) & set(await ids(charter_number=101, place_type="atm"))


async def test_a_charter_and_another_name(settings: Settings) -> None:
    with pytest.raises(InvalidOptions, match="Charter 101 is OAK TREE"):
        await ask(settings, BRANCHES, charter_number=101, credit_union="first fir")


async def test_pages_of_branches_and_changes(settings: Settings) -> None:
    whole = (await ask(settings, BRANCHES, state="TX")).data["branches"]
    second = await ask(settings, BRANCHES, state="TX", limit=3, offset=3)
    assert second.data["branches"] == whole[3:6]
    beyond = await ask(settings, BRANCHES, state="TX", offset=9)
    assert beyond.data["note"].startswith("Only 7 places fit, fewer than the offset.")
    more = [unit(60 + n, 600 + n, f"NEW {n}", A010=100 - n) for n in range(4)]
    site = Site(q2026_09=archive([*UNITS, *more], BRANCHES_NEW))
    page = await ask(settings, CHANGES, site, change="new", limit=2, offset=2)
    assert [row["charter_number"] for row in page.data["changes"]] == [601, 602]
    assert (page.data["total"], page.page.next_cursor) == (5, "4")


async def test_changes_show_who_took_the_old_addresses(settings: Settings) -> None:
    result = await ask(settings, CHANGES)
    assert (result.data["from_report_date"], result.data["to_report_date"]) == (
        "2025-09-30",
        "2026-09-30",
    )
    (row,) = result.data["changes"]
    assert (row["charter_number"], row["name"], row["total_assets_usd"]) == (
        401,
        "WILLOW",
        3_000_000,
    )
    assert row["figures_from"] == "2025-09-30"
    # Two branches and a head office are new for it. A desk it had, a box and a vendor do not count.
    assert row["now_at_its_address"] == [
        {
            "charter_number": 60201,
            "name": "FIRST FIR TEACHERS",
            "state": "TX",
            "branches_at_old_addresses": 3,
            "equity_gained_from_mergers_usd": 250_000,
        }
    ]
    assert "does not say why" in result.data["note"]
    event = result.primitives[0]
    assert event.title == "WILLOW: merged or closed"
    assert (event.start_at.date(), event.end_at.date()) == (date(2025, 9, 30), date(2026, 9, 30))


async def test_other_changes(settings: Settings) -> None:
    async def rows(change: str, **options: Any) -> list[dict[str, Any]]:
        result = await ask(settings, CHANGES, change=change, **options)
        return list(result.data["changes"])

    assert [row["charter_number"] for row in await rows("new")] == [501]
    (moved,) = await rows("charter_changed")
    assert (moved["former_charter_number"], moved["charter_number"]) == (201, 60201)
    assert (moved["former_charter_type"], moved["charter_type"]) == ("federal", "state_insured")
    (named,) = await rows("renamed")
    assert (named["former_name"], named["name"]) == ("ELM CHURCH", "ELMWOOD ST. MARY'S")
    # A longer form of the same last name is not another person.
    (led,) = await rows("new_chief_executive")
    assert led["charter_number"] == 60201
    assert led["former_chief_executive"] == "Pat3 Sample"
    assert led["chief_executive"] == "Pat3 Example"
    assert led["may_be_the_same_person"] is True
    assert led["figures_from"] == "2026-09-30"
    assert await rows("renamed", name="elm church")
    assert await rows("renamed", name="elmwood")
    assert not await rows("renamed", name="oak")
    # Fed is short for Federal, which the file leaves out.
    assert await rows("renamed", name="Elmwood Fed")


async def test_changes_filters_and_quarters(settings: Settings) -> None:
    result = await ask(settings, CHANGES, state="OH")
    assert result.data["changes"] == []
    assert "1 fit without them" in result.data["note"]
    assert not (await ask(settings, CHANGES, min_assets_usd=3_000_001)).data["changes"]
    assert (await ask(settings, CHANGES, min_assets_usd=3_000_000)).data["total"] == 1
    near = await ask(settings, CHANGES, change="new", from_quarter="2026-06")
    assert [row["charter_number"] for row in near.data["changes"]] == [501]
    with pytest.raises(InvalidOptions, match=r"not posted a file for 2025-03. The newest is"):
        await ask(settings, CHANGES, from_quarter="2025-03")
    with pytest.raises(InvalidOptions, match="Use an earlier from_quarter"):
        await ask(settings, CHANGES, from_quarter="2026-09")
    with pytest.raises(InvalidOptions, match="Set from_quarter"):
        await ask(settings, CHANGES, to_quarter="2016-12")


async def test_a_refusal_is_not_a_missing_quarter(settings: Settings) -> None:
    site = Site(q2026_12=403)
    with pytest.raises(UpstreamError, match="403"):
        await ask(settings, SEARCH, site)
    assert site.requests == ["2026-12"]
    empty = Site(q2026_09=None, q2026_06=None, q2025_09=None)
    with pytest.raises(UpstreamError, match="posted no call report file"):
        await ask(settings, SEARCH, empty)
    assert empty.requests == ["2026-12", "2026-09", "2026-06", "2026-03"]


async def test_a_changed_or_damaged_file_is_an_error(settings: Settings) -> None:
    lacking = Site(q2026_09=archive(UNITS, BRANCHES_NEW, drop="083"))
    with pytest.raises(UpstreamError, match="has no ACCT_083"):
        await ask(settings, SEARCH, lacking)
    with pytest.raises(UpstreamError, match="damaged"):
        await ask(settings, SEARCH, Site(q2026_09=b"not a zip file"))
    short = Site(q2026_09=archive([*UNITS, FULL], BRANCHES_NEW, only="L"))
    with pytest.raises(UpstreamError, match="lacks charter 701"):
        await ask(settings, GET, short, name="cedar")


async def test_files_are_read_once(settings: Settings) -> None:
    site = Site()
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    await call_adapter(adapter, SEARCH, {"state": "TX"})
    await call_adapter(adapter, BRANCHES, {"state": "TX"})
    await call_adapter(adapter, CHANGES, {})
    await http.close()
    assert site.requests == ["2026-12", "2026-09", "2025-09"]


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"state": "Atlantis"}),
        (SEARCH, {"city": "Waco, TX", "state": "OH"}),
        (SEARCH, {"min_members": 5, "max_members": 4}),
        (SEARCH, {"offers": ["time_travel"]}),
        (SEARCH, {"limit": 101}),
        (GET, {}),
        (GET, {"name": "oak", "charter_number": 101}),
        (GET, {"name": "oak", "trend_points": 13}),
        (BRANCHES, {}),
        (BRANCHES, {"place_type": "atm"}),
        (SEARCH, {"vendor": "!!"}),
        (SEARCH, {"name": "??"}),
        (SEARCH, {"city": "--"}),
        (GET, {"name": "!!"}),
        (GET, {"charter_number": 101, "state": "TX"}),
        (BRANCHES, {"city": "!!"}),
        (BRANCHES, {"county": "--"}),
        (BRANCHES, {"county": "County"}),
        (BRANCHES, {"county": "Waco, TX", "state": "OH"}),
        (BRANCHES, {"credit_union": "!!"}),
        (CHANGES, {"name": "!!"}),
        (CHANGES, {"from_quarter": "2026-09", "to_quarter": "2026-06"}),
        (CHANGES, {"from_quarter": "2015-12"}),
        (CHANGES, {"to_quarter": "2026-10"}),
    ],
)
async def test_options_that_make_no_sense_are_refused(
    settings: Settings, capability: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, capability, **options)


def test_every_number_has_a_maximum(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
    for capability in adapter.descriptor.capabilities:
        assert capability.summary.endswith("?")
        for name, option in capability.input_model.model_json_schema()["properties"].items():
            for part in option.get("anyOf", [option]):
                if part.get("type") in ("integer", "number"):
                    assert "maximum" in part, name


def test_quarters_count_back_over_years() -> None:
    assert [credit_unions._back("2026-03", n) for n in (0, 1, 4, 5)] == [
        "2026-03",
        "2025-12",
        "2025-03",
        "2024-12",
    ]
