from __future__ import annotations

import io
import json
import zipfile
from importlib import resources

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.census_business import build_adapters

ROOT = "/programs-surveys"
CBP = f"{ROOT}/cbp/datasets/2023"
REFERENCE = f"{ROOT}/cbp/technical-documentation/reference"
NAICS = f"{REFERENCE}/naics-descriptions/naics2017.txt"
COUNTIES = f"{REFERENCE}/state-county-geography-reference/georef22.txt"
METROS = f"{REFERENCE}/metro-area-geography-reference/msa_county_reference22.txt"
DETAIL = f"{CBP}/zbp23detail.zip"
STATE = f"{CBP}/cbp23st.zip"
FIRMS = f"{ROOT}/susb/tables/2023/us_state_6digitnaics_2023.txt"

N = '"N"'


def _bands(*counts: int | None) -> str:
    padded = [*counts, *([None] * (9 - len(counts)))]
    return ",".join(N if count is None else str(count) for count in padded)


def _wide(*bands: tuple[int, int, int] | None) -> str:
    """Employees, first quarter pay, annual pay and locations for each size band."""
    padded = [*bands, *([None] * (9 - len(bands)))]
    return ",".join(
        f'"N",{N},"N",{N},"N",{N},{N}'
        if band is None
        else f'"G",{band[0]},"G",1,"G",{band[1]},{band[2]}'
        for band in padded
    )


SIZES = ("<5", "5_9", "10_19", "20_49", "50_99", "100_249", "250_499", "500_999", "1000")
WIDE_HEAD = ",".join(f'"e{s}nf","e{s}","q{s}nf","q{s}","a{s}nf","a{s}","n{s}"' for s in SIZES)
BAND_HEAD = ",".join(f'"n{s}"' for s in SIZES)
JOBS_HEAD = '"emp_nf","emp","qp1_nf","qp1","ap_nf","ap","est"'

TX_SMALL = (6000, 400, 900)
FIRM_HEAD = (
    "STATE,NAICS,ENTRSIZE,FIRM,ESTB,EMPL,EMPLFL_N,PAYR,PAYRFL_N,STATEDSCR,NAICSDSCR,ENTRSIZEDSCR"
)

FILES: dict[str, str] = {
    NAICS: """"NAICS","DESCRIPTION"
"------","Total for all sectors"
"31----","Manufacturing"
"332///","Fabricated Metal Product Manufacturing"
"3327//","Machine Shops; Turned Product; and Screw, Nut, and Bolt Manufacturing"
"33271/","Machine Shops"
"332710","Machine Shops"
"33272/","Turned Product and Screw, Nut, and Bolt Manufacturing"
"333517","Machine Tool Manufacturing"
"5112//","Software Publishers"
"51121/","Software Publishers"
"511210","Software Publishers"
"621210","Offices of Dentists"
"621111","Offices of Physicians (except Mental Health Specialists)"
"62----","Health Care and Social Assistance"
"99----","Industries not classified"
""",
    COUNTIES: """"fipstate","fipscty","county_name"
"09","110","Capitol Planning Region, Connecticut"
"48","201","Harris County, Texas"
"48","301","Loving County, Texas"
"48","999","Statewide, Texas"
"13","145","Harris County, Georgia"
"27","075","Lake County, Minnesota"
"27","125","Red Lake County, Minnesota"
"35","013","Do\xb1a Ana County, New Mexico"
"11","001","District of Columbia, District of Columbia"
"17","099","LaSalle County, Illinois"
"29","189","St. Louis County, Missouri"
"56","999","Statewide, Wyoming"
""",
    METROS: """"msa","msa_name","fipstate","fipscty","county_name"
"26420","Houston-Pasadena-The Woodlands, TX Metro Area","48","201","Harris County, Texas"
"39300","Providence-Warwick, RI-MA Metro Area","44","001","Bristol County, Rhode Island"
"39300","Providence-Warwick, RI-MA Metro Area","25","005","Bristol County, Massachusetts"
"33060","Miami, OK Micro Area","40","115","Ottawa County, Oklahoma"
"33100","Miami-Fort Lauderdale-West Palm Beach, FL Metro Area","12","011","Broward County, Florida"
"49820","Zapata, TX Micro Area","48","505","Zapata County, Texas"
""",
    f"{CBP}/cbp23us.zip": f""""uscode","naics","lfo",{JOBS_HEAD},{WIDE_HEAD}
"98","------","-","G",900,"G",5,"G",45000,100,{_wide((180, 9000, 100))}
"98","------","C","G",400,"G",5,"G",20000,40,{_wide((80, 4000, 40))}
"98","31----","-","G",500,"G",5,"H",30000,20,{_wide(None, (100, 6000, 18))}
""",
    STATE: f""""fipstate","naics","lfo",{JOBS_HEAD},{WIDE_HEAD}
"48","------","-","G",900,"G",5,"G",45000,100,{_wide((180, 9000, 100))}
"48","621210","-","G",86333,"H",1156586,"J",4943086,11902,{_wide((9000, 500, 11000), TX_SMALL)}
"48","621210","C","G",4000,"G",15000,"G",60000,700,{_wide((1000, 50, 700))}
"44","621210","-","N",0,"N",0,"N",0,3,{_wide()}
""",
    f"{CBP}/cbp23co.zip": f""""fipstate","fipscty","naics",{JOBS_HEAD},{BAND_HEAD},"n1000_1"
"48","201","------","G",90,"G",5,"G",4500,10,{_bands(10)},{N}
"48","201","332710","G",300,"G",5,"G",12000,40,{_bands(10, 10, 8, 7, 4)},{N}
"09","110","332710","G",1613,"G",28322,"G",116196,129,{_bands(57, 22, 28, 14, 8)},{N}
"48","999","332710","G",50,"G",5,"G",800,6,{_bands(6)},{N}
""",
    f"{CBP}/cbp23msa.zip": f""""msa","naics",{JOBS_HEAD},{BAND_HEAD},"n1000_1"
"26420","------","G",90,"G",5,"G",4500,10,{_bands(10)},{N}
"26420","332710","G",900,"G",5,"G",60000,300,{_bands(200, 100)},{N}
"39300","332710","G",800,"G",5,"G",50000,200,{_bands(150, 50)},{N}
""",
    DETAIL: f""""zip","name","naics","est",{BAND_HEAD},"city","stabbr","cty_name"
"44060","MENTOR, OH","------",900,{_bands(800, 100)},"MENTOR","OH","LAKE"
"44060","MENTOR, OH","332710",43,{_bands(18, 11, 7, 5)},"MENTOR","OH","LAKE"
"44094","WILLOUGHBY, OH","332710",33,{_bands(16, 8, 4, 3)},"WILLOUGHBY","OH","LAKE"
"44095","EASTLAKE, OH","332710",19,{_bands(12, 4)},"EASTLAKE","OH","LAKE"
"45414","DAYTON, OH","332710",20,{_bands(6, 5, 5, 4)},"DAYTON","OH","MONTGOMERY"
"45502","SPRINGFIELD, OH","332710",7,{_bands(7)},"SPRINGFIELD","OH","CLARK"
"77002","HOUSTON, TX","332710",50,{_bands(50)},"HOUSTON","TX","HARRIS"
"99999","UNCLASSIFIED","332710",4,{_bands(4)},""," ",""
""",
    f"{CBP}/zbp23totals.zip": f""""zip","name",{JOBS_HEAD},"city","stabbr","cty_name"
"44060","MENTOR, OH","G",19000,"G",240000,"H",998877,900,"MENTOR","OH","LAKE"
"00501","HOLTSVILLE, NY","G",0,"G",0,"J",526,5,"HOLTSVILLE","NY","SUFFOLK"
""",
    FIRMS: f"""{FIRM_HEAD}
00,--,01,6437889,8361342,139831742,G,9556351319,G,United States,Total,01: Total
00,332710,01,16837,17156,223313,G,14228383,G,United States,Machine Shops,01: Total
00,332710,02,7790,7791,15166,G,774932,G,United States,Machine Shops,02: <5
00,332710,03,3432,3435,22873,G,1240277,G,United States,Machine Shops,03: 5-9
00,332710,26,2714,2734,36203,G,2105320,G,United States,Machine Shops,04: 10-19
00,332710,33,13936,13960,74242,G,4120529,G,United States,Machine Shops,05: <20
00,332710,34,2410,2528,89073,H,5845309,J,United States,Machine Shops,06: 20-99
00,332710,35,353,437,39290,G,2717532,G,United States,Machine Shops,07: 100-499
00,332710,37,16699,16925,202605,G,12683370,G,United States,Machine Shops,08: <500
00,332710,36,138,231,0,S,1545013,G,United States,Machine Shops,09: 500+
56,332710,01,36,38,491,G,37415,H,Wyoming,Machine Shops,01: Total
56,332710,02,22,22,38,J,2993,H,Wyoming,Machine Shops,02: <5
56,332710,03,5,5,32,J,1199,G,Wyoming,Machine Shops,03: 5-9
56,332710,34,6,7,198,G,11847,H,Wyoming,Machine Shops,06: 20-99
56,99,01,4,4,9,G,300,G,Wyoming,Industries not classified,01: Total
""",
}


def _adapter(settings, seen: list[httpx.Request] | None = None, **changed: str | int):
    """``changed`` maps a file name to other text, or to an error status."""

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        path = request.url.path
        name = path.rsplit("/", 1)[-1]
        body = changed.get(name.split(".")[0], FILES.get(path))
        if body is None or isinstance(body, int):
            return httpx.Response(body or 404, text="no")
        content = body.encode("latin-1")
        if name.endswith(".zip") and body != "not a zip":
            held = io.BytesIO()
            with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr(name.replace(".zip", ".txt"), content)
            content = held.getvalue()
        return httpx.Response(
            200, content=content, headers={"Last-Modified": "Thu, 26 Jun 2025 12:00:30 GMT"}
        )

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return build_adapters(settings, gateway)[0]


def _check_records(result, key: str) -> list[dict]:
    rows = result.data[key]
    ids = [item.id for item in result.primitives]
    assert result.data["count"] == len(rows) == len(ids) == len(set(ids))
    assert [item.attributes for item in result.primitives] == rows
    return rows


async def _find(settings, **options) -> list[str]:
    result = await call_adapter(_adapter(settings), "industries.search", options)
    return [row["naics"] for row in _check_records(result, "industries")]


async def _find_everyday(settings, query: str) -> list[str]:
    adapter = _adapter(settings, naics2017=_everyday_names())
    result = await call_adapter(adapter, "industries.search", {"query": query})
    return [row["naics"] for row in result.data["industries"]]


async def test_plain_words_find_an_industry_code(settings) -> None:
    seen: list[httpx.Request] = []
    result = await call_adapter(_adapter(settings, seen), "industries.search", {"query": "Dentist"})

    assert [request.url.path for request in seen] == [NAICS]
    assert _check_records(result, "industries") == [
        {
            "naics": "621210",
            "name": "Offices of Dentists",
            "digits": 6,
            "sector": "Health Care and Social Assistance",
            "same_as": [],
            "naics_version": 2017,
            "source_url": f"https://www2.census.gov{NAICS}",
        }
    ]
    assert result.primitives[0].kind == "entity"
    assert result.primitives[0].entity_type == "industry"
    assert result.primitives[0].identifiers == {"naics_code": "621210"}
    assert result.source_urls == [f"https://www2.census.gov{NAICS}"]


async def test_search_handles_plurals_order_everyday_words_and_loose_words(settings) -> None:
    assert await _find(settings, query="shop MACHINE") == ["332710", "3327"]
    assert await _find(settings, query="doctors") == ["621111"]
    assert await _find(settings, query="software company") == ["511210"]
    assert await _find(settings, query="soft") == []
    assert await _find(settings, query="of the") == []


async def test_search_joins_codes_with_the_same_businesses(settings) -> None:
    result = await call_adapter(_adapter(settings), "industries.search", {"query": "software"})
    assert result.data["industries"][0]["same_as"] == ["5112", "51121"]
    assert await _find(settings, query="software", digits=4) == ["5112"]


async def test_search_by_code_and_by_page(settings) -> None:
    assert await _find(settings, query="3327") == ["3327", "33272", "332710"]
    assert await _find(settings, query="31-33") == [
        "31-33",
        "332",
        "3327",
        "33272",
        "332710",
        "333517",
    ]
    first = await call_adapter(
        _adapter(settings), "industries.search", {"query": "3327", "limit": 2}
    )
    assert (first.page.total, first.page.next_cursor) == (3, "2")
    last = await call_adapter(
        _adapter(settings), "industries.search", {"query": "3327", "limit": 2, "offset": 2}
    )
    assert [row["naics"] for row in last.data["industries"]] == ["332710"]
    assert last.page.next_cursor is None


def _everyday_names() -> str:
    """The industry file with every code the word list points to, and names that look like them."""
    groups = json.loads(
        resources.files("pergamon.data").joinpath("census_business_words.json").read_text()
    )
    names = {code: name for group in groups for code, name in group["codes"].items()}
    names |= {
        "333921": "Elevator and Moving Stairway Manufacturing",
        "336211": "Motor Vehicle Body Manufacturing",
        "511": "Publishing Industries (except Internet)",
        "515": "Broadcasting (except Internet)",
        "519130": "Internet Publishing and Broadcasting and Web Search Portals",
        "532283": "Home Health Equipment Rental",
    }
    padded = {"31-33": "31----", "44-45": "44----", "48-49": "48----"}
    lines = [f'"{padded.get(code, code)}","{name}"' for code, name in names.items()]
    return "\n".join(['"NAICS","DESCRIPTION"', *lines, '"99----","Not classified"', ""])


async def test_every_listed_word_finds_its_industry_first(settings) -> None:
    groups = json.loads(
        resources.files("pergamon.data").joinpath("census_business_words.json").read_text()
    )
    adapter = _adapter(settings, naics2017=_everyday_names())
    words = [word for group in groups for word in group["words"]]
    assert len(words) == len(set(words)) > 1_000
    for group in groups:
        for word in group["words"] if group["codes"] else []:
            result = await call_adapter(adapter, "industries.search", {"query": word})
            first = result.data["industries"][0]
            assert next(iter(group["codes"])) in [first["naics"], *first["same_as"]], word


@pytest.mark.parametrize(
    ("query", "codes"),
    [
        ("IT services", ["541512", "541513", "541519", "541511"]),
        ("property management companies", ["531311", "531312"]),
        ("General Contractors", ["236220", "236115", "236118", "236210"]),
        ("moving company", ["484210"]),
        ("moving", ["484210", "333921"]),
        ("bank", ["522110", "522120", "522130", "621991"]),
        ("warehouse", ["493110", "493120", "493190", "48-49"]),
        ("body shop", ["811121"]),
        ("home health", ["621610", "532283"]),
        ("home health agency", ["621610"]),
        ("accounting firm", ["541211", "541219"]),
        ("staffing agency", ["561320", "561311", "561330"]),
        ("internet provider", ["517311", "517919"]),
        ("vet", ["541940"]),
        ("emergency plumbing company", ["238220"]),
        ("naics code for dentists", ["621210"]),
        ("NAICS 621210", ["621210"]),
        ("dentists 621210", ["621210"]),
        ("NAICS code: 621210", ["621210"]),
    ],
)
async def test_everyday_words_put_the_right_industry_first(
    settings, query: str, codes: list[str]
) -> None:
    adapter = _adapter(settings, naics2017=_everyday_names())
    result = await call_adapter(adapter, "industries.search", {"query": query})
    assert [row["naics"] for row in result.data["industries"]][: len(codes)] == codes
    assert "No industry" not in result.data["note"]


@pytest.mark.parametrize(
    ("query", "first"),
    [
        # The kind of business picks among the codes of a listed word.
        ("landscape contractor", "561730"),
        ("window contractor", "238350"),
        ("window manufacturer", "332321"),
        ("window store", "444190"),
        ("HVAC repair", "238220"),
        ("hvac manufacturer", "333415"),
        ("used boat dealer", "441222"),
        ("tuxedo rental shop", "532281"),
        ("home security company", "561621"),
        ("mechanical contractor", "238220"),
        ("music store", "451140"),
        ("electrical services", "238210"),
        ("mold maker", "333511"),
        ("aircraft part", "336413"),
        ("auto salvage", "423140"),
        ("delis", "722513"),
        ("taxis", "485310"),
        ("smoothies", "722515"),
        # Two listed words mean the codes that both have.
        ("sushi restaurant", "722511"),
        # The end of a phrase says what the business does.
        ("knee surgeon", "621111"),
        ("bathroom tile installation", "238340"),
        ("mini golf course", "713990"),
        # The place and the question are not part of the business.
        ("dentists in Texas", "621210"),
        ("plumbers near me", "238220"),
        ("companies in construction", "236220"),
        ("what is the naics code for plumbers", "238220"),
    ],
)
async def test_the_kind_of_business_picks_the_industry(settings, query: str, first: str) -> None:
    assert (await _find_everyday(settings, query))[0] == first


@pytest.mark.parametrize(
    ("query", "codes"),
    [
        ("roofing and siding", ["238160", "238170"]),
        ("hvac and plumbing contractors", ["238220"]),
        ("hair and nail salons", ["812112", "812113"]),
        ("kitchen and bath remodeling", ["236118"]),
        ("lawyers, accountants", ["541110", "541211"]),
        ("towing and auto repair", ["488410", "811111"]),
        ("bar and restaurant supply", ["423440"]),
        ("plumbing and hardware store", ["444130"]),
        ("bed and breakfast", ["721191"]),
    ],
)
async def test_two_trades_joined_by_and_give_both(settings, query: str, codes: list[str]) -> None:
    assert (await _find_everyday(settings, query))[: len(codes)] == codes


@pytest.mark.parametrize(
    ("query", "hint"),
    [
        # A name that only holds one of the words is a different business.
        ("boat contractor", "boat (811490 Other Personal"),
        ("dentist manufacturer software", "software (511210 Software Publishers)"),
        ("restaurant repair", "restaurant (722511 Full-Service Restaurants)"),
        ("data broker", "data (518210 Data Processing"),
        ("hotel paint studio", "paint (238320 Painting"),
        ("stairway", "stairway (333921 Elevator and Moving Stairway Manufacturing)"),
        ("office company", "Try a broader word"),
    ],
)
async def test_a_weak_match_is_a_hint_and_not_a_result(settings, query: str, hint: str) -> None:
    adapter = _adapter(settings, naics2017=_everyday_names())
    result = await call_adapter(adapter, "industries.search", {"query": query})
    assert result.data["industries"] == []
    assert hint in result.data["note"]


async def test_the_note_names_the_words_that_did_not_count(settings) -> None:
    adapter = _adapter(settings, naics2017=_everyday_names())

    async def note(query: str) -> str:
        return (await call_adapter(adapter, "industries.search", {"query": query})).data["note"]

    assert "These words are not part of the match: knee." in await note("knee surgeon")
    assert "not part of the match: emergency." in await note("emergency plumbers")
    assert "not part of the match" not in await note("home security")


async def test_excluded_businesses_are_not_matches(settings) -> None:
    adapter = _adapter(settings, naics2017=_everyday_names())
    result = await call_adapter(adapter, "industries.search", {"query": "internet publishing"})
    assert [row["naics"] for row in result.data["industries"]] == ["519130"]


async def test_a_listed_code_with_a_new_name_is_not_used(settings) -> None:
    names = FILES[NAICS].replace("Offices of Dentists", "Tooth Fairies")
    adapter = _adapter(settings, naics2017=names)
    result = await call_adapter(adapter, "industries.search", {"query": "orthodontist"})
    assert result.data["industries"] == []


async def test_search_explains_wide_codes_and_missing_ones(settings) -> None:
    adapter = _adapter(settings, naics2017=_everyday_names())

    async def note(**options) -> str:
        return (await call_adapter(adapter, "industries.search", options)).data["note"]

    assert "can also cover other kinds of business" in await note(query="wedding planner")
    assert "can also cover" not in await note(query="dentist")
    assert "No industry has the code 513210. Farms, railroads" in await note(query="513210")
    assert "No industry has the code 6212100" in await note(query="6212100")
    assert "Farms, railroads" in await note(query="farms")
    assert "Matches with codes of another length: 1" in await note(query="orthodontist", digits=4)


async def test_search_with_no_match_says_which_words_work(settings) -> None:
    result = await call_adapter(
        _adapter(settings), "industries.search", {"query": "dentist software"}
    )
    assert result.data["industries"] == []
    note = result.data["note"]
    assert "Some of the words fit these, so check them first: " in note
    assert "dentist (621210 Offices of Dentists)" in note
    assert "software (511210 Software Publishers)" in note


async def test_state_count_uses_only_the_all_forms_row(settings) -> None:
    seen: list[httpx.Request] = []
    result = await call_adapter(
        _adapter(settings, seen), "establishments.count", {"naics": "621210", "state": "tx"}
    )

    assert {request.url.path for request in seen} == {NAICS, STATE}
    assert {request.url.host for request in seen} == {"www2.census.gov"}
    (row,) = _check_records(result, "counts")
    bands = row.pop("size_bands")
    assert row == {
        "area_type": "state",
        "area_code": "TX",
        "area_name": "Texas",
        "naics": "621210",
        "industry": "Offices of Dentists",
        "year": 2023,
        "locations": 11902,
        "total_employees": 86333,
        "employees_changed_by": "under 2 percent",
        "annual_payroll_usd": 4_943_086_000,
        "payroll_changed_by": "5 percent or more",
        "locations_in_withheld_bands": 2,
        "source_url": f"https://www2.census.gov{STATE}",
    }
    assert bands[1] == {
        "employees": "5 to 9",
        "locations": 900,
        "total_employees": 6000,
        "annual_payroll_usd": 400_000,
    }
    assert len(bands) == 9
    assert bands[8]["employees"] == "1,000 or more"
    assert bands[8]["locations"] is None and "Fewer than 3" in bands[8]["missing_reason"]
    item = result.primitives[0]
    assert (item.kind, item.metric, item.value) == ("observation", "business locations", 11902)
    assert item.id == "census-business-counts:locations:2023:state:TX:621210"
    assert item.identifiers == {"state": "TX", "naics_code": "621210"}
    assert result.data["year"] == 2023
    assert result.data["file_date"] == "2025-06-26"
    assert result.source_urls == [f"https://www2.census.gov{STATE}"]


async def test_a_withheld_number_stays_empty(settings) -> None:
    result = await call_adapter(
        _adapter(settings), "establishments.count", {"naics": "621210", "state": "RI"}
    )
    row = result.data["counts"][0]
    assert row["locations"] == 3
    assert row["total_employees"] is None and row["annual_payroll_usd"] is None
    assert row["missing_reason"] == "The Census Bureau withheld this value."


async def test_empty_bands_are_filled_only_when_the_total_leaves_one_answer(settings) -> None:
    head = FILES[STATE].splitlines()[0]
    jobs = '"G",50,"G",5,"G",900'
    first, second = (30, 700, 6), (60, 900, 4)
    # Wyoming flags its band of 10 to 19 as withheld but still carries a number for payroll.
    odd = _wide(first, second).replace(f'"N",{N},"N",{N},"N",{N},{N}', f'"N",9,"N",9,"N",9,{N}', 1)
    rows = f"""{head}
"48","------","-",{jobs},10,{_wide(first, second)}
"39","------","-",{jobs},24,{_wide(first, second)}
"56","------","-",{jobs},13,{odd}
"44","------","-",{jobs},{6 * 9 - 6 + 1},{_wide(*[first] * 8)}
"""
    adapter = _adapter(settings, cbp23st=rows)

    async def count(state: str) -> tuple[dict, list, str]:
        result = await call_adapter(adapter, "establishments.count", {"state": state})
        (row,) = result.data["counts"]
        return row, [band["locations"] for band in row["size_bands"]], result.data["note"]

    row, bands, note = await count("TX")
    assert (bands, row["locations_in_withheld_bands"]) == ([6, 4, 0, 0, 0, 0, 0, 0, 0], 0)
    assert row["size_bands"][2] == {
        "employees": "10 to 19",
        "locations": 0,
        "total_employees": 0,
        "annual_payroll_usd": 0,
    }
    assert "worked out from the total" in note and "withheld size band" not in note
    assert (await count("OH"))[1] == [6, 4, 2, 2, 2, 2, 2, 2, 2]
    assert (await count("RI"))[1] == [6, 6, 6, 6, 6, 6, 6, 6, 1]

    row, bands, note = await count("WY")
    assert (bands, row["locations_in_withheld_bands"]) == ([6, 4, *[None] * 7], 3)
    assert row["size_bands"][2] == {
        "employees": "10 to 19",
        "locations": None,
        "missing_reason": "Fewer than 3 locations, so the count is withheld.",
        "total_employees": None,
        "annual_payroll_usd": None,
    }
    assert "A withheld size band holds 0, 1 or 2" in note and "worked out" not in note


@pytest.mark.parametrize("naics", ["31-33", "31", "33"])
async def test_a_sector_can_be_written_several_ways(settings, naics: str) -> None:
    result = await call_adapter(_adapter(settings), "establishments.count", {"naics": naics})
    row = result.data["counts"][0]
    assert (row["naics"], row["locations"], row["area_name"]) == ("31-33", 20, "United States")
    assert ("only the whole sector" in result.data["note"]) is (naics != "31-33")


async def test_all_industries_in_the_us_needs_no_filter(settings) -> None:
    seen: list[httpx.Request] = []
    result = await call_adapter(_adapter(settings, seen), "establishments.count", {})
    row = result.data["counts"][0]
    assert (row["naics"], row["industry"], row["locations"]) == (None, "All industries", 100)
    assert result.primitives[0].id == "census-business-counts:locations:2023:us:US:all"
    assert [request.url.path for request in seen] == [f"{CBP}/cbp23us.zip"]


async def test_zip_counts_have_jobs_only_for_all_industries(settings) -> None:
    adapter = _adapter(settings)
    one = await call_adapter(adapter, "establishments.count", {"zip": "44060", "naics": "332710"})
    row = one.data["counts"][0]
    assert (row["area_name"], row["state"], row["county"]) == ("MENTOR, OH", "OH", "LAKE")
    assert (row["locations"], row["locations_in_withheld_bands"]) == (43, 2)
    assert row["total_employees"] is None and "Try the county" in row["missing_reason"]

    every = await call_adapter(adapter, "establishments.count", {"zip": "44060"})
    row = every.data["counts"][0]
    assert (row["locations"], row["total_employees"]) == (900, 19000)
    assert row["annual_payroll_usd"] == 998_877_000
    assert every.source_urls == [
        f"https://www2.census.gov{DETAIL}",
        f"https://www2.census.gov{CBP}/zbp23totals.zip",
    ]


async def test_county_and_metro_counts(settings) -> None:
    adapter = _adapter(settings)
    county = await call_adapter(
        adapter, "establishments.count", {"county": "09110", "naics": "332710"}
    )
    row = county.data["counts"][0]
    assert (row["area_name"], row["state"]) == ("Capitol Planning Region, Connecticut", "CT")
    assert (row["locations"], row["annual_payroll_usd"]) == (129, 116_196_000)
    assert [band["locations"] for band in row["size_bands"]][:6] == [57, 22, 28, 14, 8, 0]
    metro = await call_adapter(
        adapter, "establishments.count", {"metro": "26420", "naics": "332710"}
    )
    assert metro.data["counts"][0]["locations"] == 300
    assert metro.primitives[0].identifiers == {"cbsa_code": "26420", "naics_code": "332710"}


async def test_no_row_is_not_called_zero(settings) -> None:
    adapter = _adapter(settings)
    county = await call_adapter(
        adapter, "establishments.count", {"county": "48301", "naics": "332710"}
    )
    assert county.data["counts"] == [] and county.page.total == 0
    assert "Machine Shops in Loving County, Texas" in county.data["note"]
    assert "0, 1 or 2 locations. This is not proof of zero." in county.data["note"]
    known = await call_adapter(adapter, "establishments.count", {"zip": "00501", "naics": "332710"})
    assert "0, 1 or 2 locations" in known.data["note"]
    unknown = await call_adapter(adapter, "establishments.count", {"zip": "00000"})
    assert "ZIP code 00000 is not in the 2023 file" in unknown.data["note"]


@pytest.mark.parametrize(
    ("option", "text", "code"),
    [
        ("county", "Harris County, TX", "48201"),
        ("county", "harris, texas", "48201"),
        ("county", "Harris Georgia", "13145"),
        ("county", "Harris County, Texas", "48201"),
        ("county", "Lake County, MN", "27075"),
        ("county", "Dona Ana", "35013"),
        ("metro", "Houston", "26420"),
        ("metro", "Warwick, MA", "39300"),
        ("metro", "Providence, RI-MA", "39300"),
        ("metro", "Miami, FL", "33100"),
        ("metro", "Miami, OK Micro Area", "33060"),
        ("metro", "Houston metro area", "26420"),
        ("metro", "Houston, TX Metro Area", "26420"),
        ("county", "Harris Co., TX", "48201"),
        ("county", "Saint Louis County, MO", "29189"),
        ("county", "La Salle County, IL", "17099"),
        ("county", "Washington, DC", "11001"),
    ],
)
async def test_an_area_can_be_named(settings, option: str, text: str, code: str) -> None:
    result = await call_adapter(
        _adapter(settings), "establishments.count", {option: text, "naics": "332710"}
    )
    names = {"13145": "Harris County, Georgia", "35013": "Do\u00f1a Ana County, New Mexico"}
    names |= {"29189": "St. Louis County, Missouri", "17099": "LaSalle County, Illinois"}
    names |= {"11001": "District of Columbia, District of Columbia"}
    names |= {"27075": "Lake County, Minnesota", "33060": "Miami, OK Micro Area"}
    names |= {"33100": "Miami-Fort Lauderdale-West Palm Beach, FL Metro Area"}
    if code in names:
        assert f"No row for Machine Shops in {names[code]}." in result.data["note"]
    else:
        assert result.data["counts"][0]["area_code"] == code


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (
            {"county": "Harris"},
            r"Harris County, Texas \(48201\), Harris County, Georgia \(13145\)\. Use one code",
        ),
        ({"metro": "Miami"}, r"Miami, OK Micro Area \(33060\), Miami-Fort Lauderdale"),
        ({"county": "Harris, OH"}, "Harris, OH is not a county"),
        ({"metro": "Texas"}, "Texas is not a metro area .* such as Houston, TX"),
        ({"metro": "17460"}, "17460 is not a metro area"),
        ({"county": "of the"}, "of the is not a county"),
    ],
)
async def test_an_unclear_area_name_is_refused(settings, options: dict, message: str) -> None:
    with pytest.raises(InvalidOptions, match=message):
        await call_adapter(_adapter(settings), "establishments.count", options)


async def test_changed_boundaries_are_named_only_when_they_can_be_the_cause(settings) -> None:
    for text, changed in (("Harris, OH", False), ("Fairfield, CT", True), ("09001", True)):
        with pytest.raises(InvalidOptions) as error:
            await call_adapter(_adapter(settings), "establishments.count", {"county": text})
        assert ("planning regions" in str(error.value)) is changed


async def test_wrong_codes_are_explained(settings) -> None:
    with pytest.raises(InvalidOptions, match="Connecticut has planning regions"):
        await call_adapter(_adapter(settings), "establishments.count", {"county": "09001"})
    with pytest.raises(InvalidOptions, match="2017 codes"):
        await call_adapter(_adapter(settings), "establishments.count", {"naics": "513210"})


async def test_zip_codes_rank_inside_one_state(settings) -> None:
    options = {"naics": "332710", "area": "zip", "state": "oh", "limit": 2}
    adapter = _adapter(settings)
    first = await call_adapter(adapter, "establishments.top_areas", options)
    assert _check_records(first, "areas")[0] == {
        "rank": 1,
        "area_type": "zip",
        "area_code": "44060",
        "area_name": "MENTOR, OH",
        "state": "OH",
        "county": "LAKE",
        "naics": "332710",
        "industry": "Machine Shops",
        "year": 2023,
        "min_employees": None,
        "locations": 43,
        "is_minimum": False,
        "could_be_up_to": 43,
        "locations_of_all_sizes": 43,
        "source_url": f"https://www2.census.gov{DETAIL}",
    }
    assert (first.page.total, first.page.next_cursor) == (5, "2")
    assert (
        "has 4 such locations with no ZIP code or state. Some may be in Ohio" in first.data["note"]
    )
    second = await call_adapter(adapter, "establishments.top_areas", options | {"offset": 2})
    assert [(r["rank"], r["area_code"]) for r in second.data["areas"]] == [
        (3, "45414"),
        (4, "44095"),
    ]
    last = await call_adapter(adapter, "establishments.top_areas", options | {"offset": 4})
    assert [r["area_code"] for r in last.data["areas"]] == ["45502"]
    assert last.page.next_cursor is None


async def test_a_minimum_size_adds_bands_and_flags_withheld_ones(settings) -> None:
    result = await call_adapter(
        _adapter(settings),
        "establishments.top_areas",
        {"naics": "332710", "area": "zip", "state": "OH", "min_employees": 10},
    )
    found = [
        (r["area_code"], r["locations"], r["is_minimum"], r["could_be_up_to"])
        for r in result.data["areas"]
    ]
    # Every hidden location is in a band above the minimum, so each count is exact. Springfield
    # has none at this size.
    assert found == [
        ("44060", 14, False, 14),
        ("44094", 9, False, 9),
        ("45414", 9, False, 9),
        ("44095", 3, False, 3),
    ]
    assert result.primitives[0].id.endswith(":zip:44060:332710:10+")
    assert result.primitives[0].title.endswith("in MENTOR, OH 44060: 14 locations (2023)")
    for caution in ("is_minimum", "Areas that may"):
        assert caution not in result.data["note"]


async def test_a_minimum_size_gives_the_range_the_bands_allow(settings) -> None:
    rows = f""""zip","name","naics","est",{BAND_HEAD},"city","stabbr","cty_name"
"44001","A, OH","------",900,{_bands(900)},"A","OH","LORAIN"
"44001","A, OH","332710",17,{_bands(5, 4, None, 6)},"A","OH","LORAIN"
"44002","B, OH","332710",9,{_bands(5, 3)},"B","OH","LORAIN"
"44003","C, OH","332710",9,{_bands(5, None, None, 3)},"C","OH","LORAIN"
"44004","D, OH","332710",22,{_bands(6, 4)},"D","OH","LORAIN"
"99999","UNCLASSIFIED","332710",9,{_bands(4, None, 3)},""," ",""
"""
    adapter = _adapter(settings, zbp23detail=rows)
    options = {"naics": "332710", "area": "zip", "state": "OH", "min_employees": 20}
    result = await call_adapter(adapter, "establishments.top_areas", options)
    found = {
        r["area_code"]: (r["locations"], r["is_minimum"], r["could_be_up_to"])
        for r in result.data["areas"]
    }
    # A hides 2, and the band from 10 to 19 can hold both. D hides 12, at most 2 of them there.
    assert found == {"44001": (6, True, 8), "44003": (3, True, 4), "44004": (10, True, 12)}
    assert result.primitives[0].title.endswith("in D, OH 44004: at least 10 locations (2023)")
    note = result.data["note"]
    assert "Where is_minimum is true" in note
    assert "whose counts are withheld: 1." in note
    assert "0 to 2 such locations with no ZIP code or state. Some may be in Ohio." in note

    result = await call_adapter(
        adapter, "establishments.top_areas", options | {"min_employees": 500}
    )
    # Of the 12 that D hides, each band holds at most 2, so 4 have 500 or more employees.
    (row,) = result.data["areas"]
    assert row["area_code"] == "44004"
    assert (row["locations"], row["could_be_up_to"]) == (2, 4)


async def test_places_that_are_not_areas_stay_out_of_the_ranking(settings) -> None:
    adapter = _adapter(settings)
    zips = await call_adapter(
        adapter, "establishments.top_areas", {"naics": "332710", "area": "zip"}
    )
    assert zips.data["areas"][0]["area_code"] == "77002"
    assert "99999" not in [r["area_code"] for r in zips.data["areas"]]
    assert "4 more locations are not tied to one ZIP code" in zips.data["note"]
    counties = await call_adapter(
        adapter, "establishments.top_areas", {"naics": "332710", "area": "county"}
    )
    assert [r["area_code"] for r in counties.data["areas"]] == ["09110", "48201"]
    assert "6 more locations are not tied to one county" in counties.data["note"]


async def test_a_metro_counts_in_each_of_its_states(settings) -> None:
    adapter = _adapter(settings)
    options = {"naics": "332710", "area": "metro"}
    for state, codes in (("MA", ["39300"]), ("RI", ["39300"]), ("TX", ["26420"]), ("OH", [])):
        result = await call_adapter(adapter, "establishments.top_areas", options | {"state": state})
        assert [r["area_code"] for r in result.data["areas"]] == codes
    assert result.data["note"].startswith("No area has a published count")


async def test_states_rank_with_one_row_each(settings) -> None:
    result = await call_adapter(
        _adapter(settings), "establishments.top_areas", {"naics": "621210", "area": "state"}
    )
    assert [(r["area_code"], r["locations"]) for r in result.data["areas"]] == [
        ("TX", 11902),
        ("RI", 3),
    ]
    assert result.data["areas"][0]["annual_payroll_usd"] == 4_943_086_000


async def test_firms_by_size_label_overlapping_rows(settings) -> None:
    seen: list[httpx.Request] = []
    result = await call_adapter(_adapter(settings, seen), "firms.by_size", {"naics": "332710"})
    assert FIRMS in {request.url.path for request in seen}
    rows = {row["company_employees"]: row for row in _check_records(result, "sizes")}
    assert rows["20 to 99"] == {
        "company_employees": "20 to 99",
        "overlaps_other_rows": False,
        "firms": 2410,
        "locations": 2528,
        "total_employees": 89073,
        "employees_changed_by": "2 to 5 percent",
        "annual_payroll_usd": 5_845_309_000,
        "payroll_changed_by": "5 percent or more",
        "area_code": "US",
        "area_name": "United States",
        "naics": "332710",
        "industry": "Machine Shops",
        "year": 2023,
        "source_url": f"https://www2.census.gov{FIRMS}",
    }
    assert [name for name, row in rows.items() if row["overlaps_other_rows"]] == [
        "all sizes",
        "under 20",
        "under 500",
    ]
    separate = sum(row["firms"] for row in rows.values() if not row["overlaps_other_rows"])
    assert separate == result.data["firms_of_all_sizes"] == 16837
    assert result.data["firms_in_withheld_sizes"] == 0
    assert rows["500 or more"]["total_employees"] is None
    assert rows["500 or more"]["missing_reason"] == "The Census Bureau withheld this value."
    assert result.primitives[4].id == "census-business-counts:firms:2023:US:332710:20-99"


async def test_missing_firm_sizes_are_named(settings) -> None:
    result = await call_adapter(
        _adapter(settings), "firms.by_size", {"naics": "332710", "state": "WY"}
    )
    assert result.data["withheld_sizes"] == ["10 to 19", "100 to 499", "500 or more"]
    assert (result.data["firms_of_all_sizes"], result.data["firms_in_withheld_sizes"]) == (36, 3)
    assert result.data["worked_out_sizes"] == []
    assert "Each of the withheld_sizes has 0, 1 or 2 firms" in result.data["note"]
    assert result.primitives[0].identifiers == {"naics_code": "332710", "state": "WY"}
    none = await call_adapter(
        _adapter(settings), "firms.by_size", {"naics": "621210", "state": "WY"}
    )
    assert none.data["sizes"] == [] and none.data["firms_of_all_sizes"] is None
    assert "not proof of zero" in none.data["note"]


async def test_firm_sizes_that_follow_from_the_totals_are_worked_out(settings) -> None:
    rows = """56,332710,05,27,27,70,J,4192,H,Wyoming,Machine Shops,05: <20
56,332710,37,35,37,480,G,36707,H,Wyoming,Machine Shops,08: <500
56,99,"""
    adapter = _adapter(settings, us_state_6digitnaics_2023=FILES[FIRMS].replace("56,99,", rows, 1))
    result = await call_adapter(adapter, "firms.by_size", {"naics": "332710", "state": "WY"})
    assert result.data["worked_out_sizes"] == [
        {"company_employees": "10 to 19", "firms": 0},
        {"company_employees": "100 to 499", "firms": 2},
        {"company_employees": "500 or more", "firms": 1},
    ]
    assert (result.data["withheld_sizes"], result.data["firms_in_withheld_sizes"]) == ([], 0)
    assert "worked_out_sizes" in result.data["note"]
    assert "withheld_sizes" not in result.data["note"]
    assert len(result.data["sizes"]) == len(result.primitives) == 6


async def test_an_unknown_firm_size_is_an_error(settings) -> None:
    changed = FILES[FIRMS].replace("03: 5-9", "03: 5-14")
    with pytest.raises(UpstreamError, match="firm size this reader does not know"):
        await call_adapter(
            _adapter(settings, us_state_6digitnaics_2023=changed),
            "firms.by_size",
            {"naics": "332710"},
        )


async def test_other_firm_years_use_their_own_file(settings) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(UpstreamError):
        await call_adapter(_adapter(settings, seen), "firms.by_size", {"year": 2021})
    assert [r.url.path for r in seen] == [
        f"{ROOT}/susb/datasets/2021/us_state_6digitnaics_2021.txt"
    ]
    # The 2022 file adds sales and moves the later columns.
    sales = (
        "STATE,NAICS,ENTRSIZE,FIRM,ESTB,EMPL,EMPLFL_N,PAYR,PAYRFL_N,RCPT,RCPTFL_N,STATEDSCR,"
        "NAICSDSCR,ENTRSIZEDSCR\n"
        "00,--,01,6395635,8298562,135748407,G,8965035263,G,50848996830,G,United States,Total,"
        "01: Total\n"
        "56,99,01,66,66,206,H,5908,G,34908,G,Wyoming,Industries not classified,01: Total\n"
    )
    adapter = _adapter(settings, us_state_6digitnaics_2022=sales)
    result = await call_adapter(adapter, "firms.by_size", {"year": 2022})
    assert result.data["year"] == result.data["sizes"][0]["year"] == 2022
    assert result.data["sizes"][0]["annual_sales_usd"] == 50_848_996_830_000


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("industries.search", {"query": "a"}),
        ("industries.search", {"query": "dentist", "digits": 7}),
        ("industries.search", {"query": "dentist", "url": "https://example.org"}),
        ("establishments.count", {"naics": "6"}),
        ("establishments.count", {"naics": "31-34"}),
        ("establishments.count", {"state": "PR"}),
        ("establishments.count", {"zip": "7700"}),
        ("establishments.count", {"zip": "77002", "state": "TX"}),
        ("establishments.count", {"county": "Harris", "state": "TX"}),
        ("establishments.top_areas", {"area": "zip"}),
        ("establishments.top_areas", {"naics": "332710", "area": "city"}),
        ("establishments.top_areas", {"naics": "332710", "area": "state", "state": "TX"}),
        ("establishments.top_areas", {"naics": "332710", "area": "zip", "min_employees": 15}),
        ("establishments.top_areas", {"naics": "332710", "area": "zip", "limit": 201}),
        ("firms.by_size", {"year": 2019}),
    ],
)
async def test_bad_options_are_refused(settings, capability: str, options: dict) -> None:
    with pytest.raises(ValidationError):
        await call_adapter(_adapter(settings), capability, options)


async def test_a_publisher_error_is_not_an_empty_answer(settings) -> None:
    with pytest.raises(UpstreamError):
        await call_adapter(_adapter(settings, cbp23st=503), "establishments.count", {"state": "TX"})
    with pytest.raises(UpstreamError, match="not a ZIP"):
        await call_adapter(
            _adapter(settings, cbp23st="not a zip"), "establishments.count", {"state": "TX"}
        )


async def test_a_damaged_zip_is_an_error_and_is_read_again(settings) -> None:
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w", zipfile.ZIP_STORED) as archive:
        # Long enough that reading the first two lines does not reach the end.
        archive.writestr("cbp23st.txt", FILES[STATE] + FILES[STATE].splitlines()[-1] * 100)
    good = held.getvalue()
    at = good.rindex(b"4943086")
    method = good.rindex(b"PK\x01\x02") + 10
    bodies = [
        good[:at] + b"0000000" + good[at + 7 :],
        good[:method] + b"\x63" + good[method + 1 :],
        good,
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=bodies.pop(0))

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = build_adapters(settings, gateway)[0]
    for _ in range(2):
        with pytest.raises(UpstreamError, match="damaged"):
            await call_adapter(adapter, "establishments.count", {"state": "TX"})
    result = await call_adapter(adapter, "establishments.count", {"state": "TX"})
    assert result.data["counts"][0]["locations"] == 100


@pytest.mark.parametrize(
    ("name", "path", "capability", "options"),
    [
        ("naics2017", NAICS, "industries.search", {"query": "dentist"}),
        ("georef22", COUNTIES, "establishments.count", {"county": "48201"}),
        ("msa_county_reference22", METROS, "establishments.count", {"metro": "26420"}),
        ("us_state_6digitnaics_2023", FIRMS, "firms.by_size", {"state": "WY"}),
    ],
)
async def test_a_text_file_cut_short_is_an_error(
    settings, name: str, path: str, capability: str, options: dict
) -> None:
    lines = FILES[path].splitlines(keepends=True)
    for cut in ("".join(lines[:-1]), FILES[path][:-1]):
        with pytest.raises(UpstreamError, match="cut short"):
            await call_adapter(_adapter(settings, **{name: cut}), capability, options)


async def test_a_row_with_a_missing_column_is_an_error(settings) -> None:
    changed = FILES[STATE].replace('"48","621210","-",', '"48","621210",')
    with pytest.raises(UpstreamError, match="wrong number of columns"):
        await call_adapter(
            _adapter(settings, cbp23st=changed),
            "establishments.count",
            {"state": "TX", "naics": "621210"},
        )


async def test_a_zip_code_belongs_to_its_state_and_not_to_its_name(settings) -> None:
    rows = FILES[DETAIL].replace('"MENTOR, OH","3327', '"MENTOR","3327')
    result = await call_adapter(
        _adapter(settings, zbp23detail=rows),
        "establishments.top_areas",
        {"naics": "332710", "area": "zip", "state": "OH", "limit": 1},
    )
    assert result.data["areas"][0]["area_code"] == "44060"


@pytest.mark.parametrize(
    ("name", "path", "old", "new", "column", "capability", "options"),
    [
        ("cbp23st", STATE, '"est"', '"units"', "est", "establishments.count", {"state": "TX"}),
        ("cbp23st", STATE, '"n5_9"', '"n5"', "n5_9", "establishments.count", {"state": "TX"}),
        (
            "naics2017",
            NAICS,
            '"DESCRIPTION"',
            '"TITLE"',
            "DESCRIPTION",
            "industries.search",
            {"query": "dentist"},
        ),
        ("us_state_6digitnaics_2023", FIRMS, "FIRM,", "FIRMS,", "FIRM", "firms.by_size", {}),
    ],
)
async def test_a_missing_column_is_named(
    settings, name: str, path: str, old: str, new: str, column: str, capability: str, options: dict
) -> None:
    adapter = _adapter(settings, **{name: FILES[path].replace(old, new, 1)})
    with pytest.raises(UpstreamError, match=f"no longer has the column {column}$"):
        await call_adapter(adapter, capability, options)


async def test_a_new_layout_is_an_error_and_not_zero(settings) -> None:
    adapter = _adapter(settings, cbp23st=FILES[STATE].replace('"------"', "------"))
    with pytest.raises(UpstreamError, match="changed the layout"):
        await call_adapter(adapter, "establishments.count", {"state": "TX"})


async def test_rows_split_across_reads_are_kept(settings, monkeypatch) -> None:
    monkeypatch.setattr("pergamon.providers.census_business._CHUNK", 37)
    result = await call_adapter(
        _adapter(settings), "establishments.top_areas", {"naics": "332710", "area": "zip"}
    )
    assert result.data["total"] == 6


async def test_a_firm_file_sent_whole_is_asked_for_again_in_parts(settings) -> None:
    small = settings.model_copy(update={"max_response_bytes": 64_000})
    body = (FILES[FIRMS] + "56,99,99,0,0,0,G,0,G,x,x,x\n" * 4_000).encode()
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if not request.url.query or not serves_parts:
            return httpx.Response(200, content=body)
        start = int(request.headers["range"].removeprefix("bytes=").split("-")[0])
        part = body[start : start + 64_000]
        where = f"bytes {start}-{start + len(part) - 1}/{len(body)}"
        return httpx.Response(206, content=part, headers={"Content-Range": where})

    def adapter():
        gateway = HttpGateway(small, transport=httpx.MockTransport(handler), resolve_dns=False)
        return build_adapters(small, gateway)[0]

    serves_parts = True
    result = await call_adapter(adapter(), "firms.by_size", {})
    assert result.data["firms_of_all_sizes"] == 6437889
    plain = f"https://www2.census.gov{FIRMS}"
    assert seen == [plain, f"{plain}?part=0", f"{plain}?part=0"]
    assert result.source_urls == [plain]

    serves_parts = False
    with pytest.raises(UpstreamError, match="exceeds the size limit. Try again") as caught:
        await call_adapter(adapter(), "firms.by_size", {})
    assert caught.value.retryable


async def test_equal_counts_rank_the_bigger_market_first(settings) -> None:
    rows = f""""44001","A, OH","332710",9,{_bands(6, 3)},"A","OH","LORAIN"
"44002","B, OH","332710",12,{_bands(9, 3)},"B","OH","LORAIN"
"""
    adapter = _adapter(
        settings, zbp23detail=FILES[DETAIL].split('"44060","MENTOR, OH","3')[0] + rows
    )
    result = await call_adapter(
        adapter,
        "establishments.top_areas",
        {"naics": "332710", "area": "zip", "min_employees": 5},
    )
    assert [r["area_code"] for r in result.data["areas"]] == ["44002", "44001"]


async def test_a_file_is_read_once(settings) -> None:
    seen: list[httpx.Request] = []
    adapter = _adapter(settings, seen)
    for state in ("TX", "RI"):
        await call_adapter(adapter, "establishments.count", {"naics": "621210", "state": state})
    assert len(seen) == 2


def test_every_operation_has_typed_records(settings) -> None:
    adapter = _adapter(settings)
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
    assert adapter.descriptor.attribution == "U.S. Census Bureau"
