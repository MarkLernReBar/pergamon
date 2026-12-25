from __future__ import annotations

import itertools
import re

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import business_dynamics
from pergamon.providers.business_dynamics import build_adapters

ROOT = "/programs-surveys/bds"
TABLES = f"{ROOT}/tables/time-series"
NAICS = "/programs-surveys/cbp/technical-documentation/reference/naics-descriptions/naics2017.txt"

# The publisher's column order. Every number below is made up.
COLUMNS = (
    "firms,estabs,emp,denom,estabs_entry,estabs_entry_rate,estabs_exit,estabs_exit_rate,"
    "job_creation,job_creation_births,job_creation_continuers,job_creation_rate_births,"
    "job_creation_rate,job_destruction,job_destruction_deaths,job_destruction_continuers,"
    "job_destruction_rate_deaths,job_destruction_rate,net_job_creation,net_job_creation_rate,"
    "reallocation_rate,firmdeath_firms,firmdeath_estabs,firmdeath_emp"
).split(",")
YEARS = [str(year) for year in range(2004, 2024)]
STATES = ("06", "47", "48")
COUNTIES = (("06", "037"), ("48", "201"), ("48", "301"), ("48", "999"))
METROS = ("26420", "38900", "49820")
SECTORS = ("23", "31-33", "72")
GROUPS = ("2361", "7211", "7225")
COARSE = ("a) 0", "b) 1 to 5", "c) 6 to 10", "d) 11+", "e) Left Censored")
FINE = ("a) 0", "b) 1", "c) 2", "d) 3", "e) 4", "f) 5", "g) 6 to 10", "h) Left Censored")

Cells = dict[str, str]
# Cells that differ from the made-up rule in ``_cells``, by table and key.
SPECIAL: dict[tuple[str, ...], Cells] = {
    ("_st_cty_sec", "2023", "48", "301", "72"): {"firms": "3", "estabs_entry": "D"},
    ("_st_cty_sec", "2023", "48", "999", "72"): {"estabs_entry": "9999"},
    ("_st_cty_sec", "2023", "48", "201", "31-33"): {"estabs": "0", "net_job_creation_rate": "N"},
    ("_msa_sec_fac", "2023", "49820", "72", "a) 0"): {"firms": "D", "emp": "D"},
    ("_st_fac", "2023", "47", "a) 0"): {"firms": "0", "emp": "0"},
    ("_st", "2023", "47"): {"net_job_creation": "-55", "net_job_creation_rate": "-3.250"},
    ("_fa", "2023", "c) 2"): {"firms": "S"},
    ("_fa", "2010", "h) Left Censored"): {"firms": "X"},
    ("_st", "2009", "47"): {"firms": "0"},
    ("_msa_sec", "2023", "49820", "31-33"): {"firms": "D"},
    ("_msa_sec_fac", "2023", "49820", "31-33", "b) 1 to 5"): {"firms": "D"},
    ("_vcn4", "2023", "7211"): {"estabs": "40"},
    ("", "2014"): {"firms": "2000"},
    ("", "2023"): {"firms": "2500", "estabs": "D"},
}


def _cells(table: str, key: tuple[str, ...]) -> list[str]:
    """Numbers that no two columns or rows of a table share."""
    base = 100 + int(key[0]) - 2000 + 1000 * sum(int(re.sub(r"\D", "", k) or 7) for k in key[1:])
    row = {
        name: f"{base % 97}.{at:03}" if "rate" in name else str(base + at * 100_000)
        for at, name in enumerate(COLUMNS)
    }
    return list((row | SPECIAL.get((table, *key), {})).values())


def _table(name: str, keys: str, *parts: object) -> bytes:
    lines = [",".join(("year", *filter(None, keys.split(",")), *COLUMNS))]
    for combo in itertools.product(YEARS, *parts):  # type: ignore[call-overload]
        key = tuple(itertools.chain.from_iterable((p,) if isinstance(p, str) else p for p in combo))
        lines.append(",".join((*key, *_cells(name, key))))
    return "\n".join([*lines, ""]).encode()


BUILT = {
    "": ("",),
    "_fac": ("fagecoarse", COARSE),
    "_fa": ("fage", FINE),
    "_fz": ("fsize", ("a) 1 to 4", "b) 1000 to 2499", "c) 10000+")),
    "_sec": ("sector", SECTORS),
    "_sec_fac": ("sector,fagecoarse", SECTORS, COARSE),
    "_vcn4": ("vcnaics4", GROUPS),
    "_vcn4_fac": ("vcnaics4,fagecoarse", GROUPS, COARSE),
    "_st": ("st", STATES),
    "_st_fac": ("st,fagecoarse", STATES, COARSE),
    "_st_sec": ("st,sector", STATES, SECTORS),
    "_st_sec_fac": ("st,sector,fagecoarse", STATES, SECTORS, COARSE),
    "_st_sec_fa": ("st,sector,fage", STATES, SECTORS, FINE),
    "_st_sec_fz": ("st,sector,fsize", STATES, SECTORS, ("a) 1 to 4", "b) 5 to 9")),
    "_msa": ("msa", METROS),
    "_msa_fac": ("msa,fagecoarse", METROS, COARSE),
    "_msa_fzc": ("msa,fsizecoarse", METROS, ("a) 1 to 19", "b) 500+")),
    "_msa_sec": ("msa,sector", METROS, SECTORS),
    "_msa_sec_fac": ("msa,sector,fagecoarse", METROS, SECTORS, COARSE),
    "_msa_sec_fzc": ("msa,sector,fsizecoarse", METROS, SECTORS, ("a) 1 to 19", "b) 500+")),
    "_st_cty": ("st,cty", COUNTIES),
    "_st_cty_fac": ("st,cty,fagecoarse", COUNTIES, COARSE),
    "_st_cty_sec": ("st,cty,sector", COUNTIES, SECTORS),
}
FILES: dict[str, bytes] = {
    f"{TABLES}/2023/bds2023{name}.csv": _table(name, *spec) for name, spec in BUILT.items()
} | {
    # The folder of the next release is up before its files are.
    f"{TABLES}/": b'<a href="/programs-surveys/bds/tables/">up</a> <a href="2022/">2022/</a> '
    b'<a href="2023/">2023/</a> <a href="2024/">2024/</a>',
    f"{ROOT}/technical-documentation/label_cbsa.csv": (
        '\ufeffcbsa,name,availability\n00000,National (50 States + DC),2\n26420,"Houston, TX",1\n'
        '38900,"Portland-Vancouver, OR-WA",1\n49820,"Zapata, TX",1\n13740,"Billings, MT",1\n'
        '34580,"Mount Vernon-Anacortes, WA",1\n40580,"Rocky Mount, NC",1\n'
        '31740,"Manhattan, KS",1\n35620,"New York-Newark, NY-NJ",1\n33100,"Miami, FL",1\n'
        '41860,"San Francisco-Oakland, CA",1\n28660,"Killeen-Temple, TX",1\n'
    ).encode(),
    f"{ROOT}/technical-documentation/label_county.csv": (
        "\ufeffstate,county,geoid,name,availability\n48,000,48000,Texas,2\n"
        '06,037,06037,"Los Angeles, CA",1\n48,201,48201,"Harris, TX",1\n'
        '48,301,48301,"Loving, TX",1\n13,145,13145,"Harris, GA",1\n24,005,24005,"Baltimore, MD",1\n'
        '24,510,24510,"Baltimore, MD",1\n35,013,35013,"Doña Ana, NM",1\n'
        '17,099,17099,"LaSalle, IL",1\n'
        '22,071,22071,"Orleans, LA",1\n09,110,09110,"Capitol, CT",1\n02,110,02110,"Juneau, AK",1\n'
        '32,510,32510,"Carson City, NV",1\n22,031,22031,"De Soto, LA",1\n'
        '30,111,30111,"Yellowstone, MT",1\n36,061,36061,"New York, NY",1\n'
        '06,075,06075,"San Francisco, CA",1\n12,086,12086,"Miami-Dade, FL",1\n'
        '16,015,16015,"Boise, ID",1\n'
    ).encode(),
    f"{ROOT}/technical-documentation/label_naics.csv": (
        '\ufeffnaics,name,indlevel\n00,"All NAICS Sectors",2\n11,"Agriculture, Forestry",2\n'
        '111,"Crop Production",3\n23,"Construction",2\n236,"Construction of Buildings",3\n'
        '2361,"Residential Building Construction",4\n238,"Specialty Trade Contractors",3\n'
        '2381,"Foundation, Structure, and Building Exterior Contractors",4\n'
        '52,"Finance and Insurance",2\n524,"Insurance Carriers and Related Activities",3\n'
        '5242,"Agencies, Brokerages, and Other Insurance Related Activities",4\n'
        '61,"Educational Services",2\n71,"Arts, Entertainment, and Recreation",2\n'
        '31-33,"Manufacturing",2\n'
        '51,"Information",2\n72,"Accommodation and Food Services",2\n721,"Accommodation",3\n'
        '7211,"Traveler Accommodation",4\n722,"Food Services and Drinking Places",3\n'
        '7225,"Restaurants and Other Eating Places",4\n81,"Other Services",2\n92,"Government",2\n'
    ).encode(),
    NAICS: b'"NAICS","DESCRIPTION"\n"72----","Accommodation and Food Services"\n'
    b'"722511","Full-Service Restaurants"\n"722513","Limited-Service Restaurants"\n'
    b'"31----","Manufacturing"\n"238160","Roofing Contractors"\n'
    b'"236220","Commercial and Institutional Building Construction"\n'
    b'"524210","Insurance Agencies and Brokerages"\n'
    b'"813110","Religious Organizations"\n'
    b'"611620","Sports and Recreation Instruction"\n"99----","Industries not classified"\n',
}


class Census:
    """A file server that keeps the requested byte ranges, and can ignore them."""

    def __init__(self) -> None:
        self.files = dict(FILES)
        self.asked: list[tuple[str, int, int]] = []
        self.status = 200
        self.refused = ""
        self.whole: set[str] = set()  # Addresses that always send the whole file.
        self.dates: dict[str, str] = {}
        self.cut = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        assert request.url.host == "www2.census.gov"
        if self.refused and self.refused in path:
            return httpx.Response(403)
        if self.status != 200:
            return httpx.Response(self.status)
        if path not in self.files:
            return httpx.Response(404)
        content = self.files[path]
        date = self.dates.get(path, "Thu, 25 Sep 2025 11:47:11 GMT")
        found = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("range", ""))
        address = path + ("?" + request.url.query.decode() if request.url.query else "")
        if not found or address in self.whole:
            return httpx.Response(200, content=content, headers={"last-modified": date})
        assert request.headers["accept-encoding"] == "identity"
        first, last = int(found[1]), int(found[2])
        self.asked.append((address.rpartition("/")[2], first, last))
        part = content[first : last + 1]
        return httpx.Response(
            206,
            content=part[:-1] if self.cut else part,
            headers={
                "content-range": f"bytes {first}-{first + len(part) - 1}/{len(content)}",
                "last-modified": date,
            },
        )


@pytest.fixture
def census() -> Census:
    return Census()


@pytest.fixture
def adapter(settings, census):
    http = HttpGateway(settings, transport=httpx.MockTransport(census), resolve_dns=False)
    return build_adapters(settings, http)[0]


@pytest.fixture
def large(monkeypatch):
    """Treat every table as too large to read whole."""
    monkeypatch.setattr(business_dynamics, "_SMALL", 0)
    monkeypatch.setattr(business_dynamics, "_HEAD", 700)
    monkeypatch.setattr(business_dynamics, "_WINDOW", 1_200)
    monkeypatch.setattr(business_dynamics, "_PROBE", 900)


def cell(table: str, column: str, *key: str) -> float:
    return float(_cells(table, key)[COLUMNS.index(column)])


async def test_states_rank_by_new_firms_and_keep_every_published_number(adapter):
    result = await call_adapter(adapter, "growth.rank", {"rank": "states"})
    data = result.data
    assert [row["area_name"] for row in data["states"]] == ["Texas", "California", "Tennessee"]
    top, last = data["states"][0], data["states"][-1]
    assert (top["rank"], top["area_code"], top["year"], top["naics"]) == (1, "TX", 2023, None)
    assert top["new_firms"] == cell("_st_fac", "firms", "2023", "48", "a) 0")
    assert top["new_firm_jobs"] == cell("_st_fac", "emp", "2023", "48", "a) 0")
    assert top["new_firm_share_percent"] == round(100 * top["new_firms"] / top["firms"], 2)
    for column, name in business_dynamics._FIELDS.items():
        assert top[name] == cell("_st", column, "2023", "48"), column
    assert set(business_dynamics._FIELDS) == set(COLUMNS)
    assert top["missing"] == {}
    # A published zero is a zero, and it has a rank.
    assert (last["new_firms"], last["new_firm_share_percent"], last["rank"]) == (0, 0, 3)
    assert (last["net_jobs"], last["net_jobs_percent"]) == (-55, -3.25)
    assert (data["count"], data["total"], data["ranked_by"]) == (3, 3, "new_firms")
    assert (data["year"], data["newest_year"], data["file_date"]) == (2023, 2023, "2025-09-25")
    assert "Year 2023 covers March 2022 to March 2023. The newest published is 2023" in data["note"]
    item = result.primitives[0]
    assert (item.metric, item.value, item.unit) == ("new firms", top["new_firms"], "firms")
    assert item.identifiers == {"state": "TX"}
    assert item.title == f"All industries in Texas: new firms {top['new_firms']:,} (2023)"


async def test_every_number_cites_the_file_that_holds_it(adapter):
    folder = f"https://www2.census.gov{TABLES}/2023"
    base, ages = f"{folder}/bds2023_st.csv", f"{folder}/bds2023_st_fac.csv"
    for rank_by, url, unit in (
        ("new_firms", ages, "firms"),
        ("new_firm_share_percent", ages, "percent"),
        ("new_locations", base, "locations"),
        ("net_jobs", base, "jobs"),
        ("jobs_added", base, "jobs"),
        ("jobs_lost", base, "jobs"),
    ):
        options = {"rank": "states", "rank_by": rank_by}
        result = await call_adapter(adapter, "growth.rank", options)
        assert result.source_urls == [base, ages]
        row, item = result.data["states"][0], result.primitives[0]
        assert (row["source_url"], row["new_firms_source_url"]) == (base, ages)
        assert (item.metric, str(item.url), item.unit) == (rank_by.replace("_", " "), url, unit)
    trend = await call_adapter(adapter, "growth.trend", {"state": "TX"})
    assert trend.source_urls == [base, ages]
    assert trend.data["years"][0]["new_firms_source_url"] == ages
    options = {"county": "48201", "industry": "23"}
    county = await call_adapter(adapter, "growth.trend", options)
    assert county.source_urls == [f"{folder}/bds2023_st_cty_sec.csv"]
    assert "new_firms_source_url" not in county.data["years"][0]


async def test_a_share_of_nothing_says_there_is_nothing_to_divide_by(adapter):
    options = {"state": "TN", "from_year": 2009, "to_year": 2009}
    row = (await call_adapter(adapter, "growth.trend", options)).data["years"][0]
    assert (row["firms"], row["new_firm_share_percent"]) == (0, None)
    assert row["missing"] == {"new_firm_share_percent": "no rate, nothing to divide by"}


async def test_the_lowest_come_first_and_pages_follow_each_other(adapter):
    options = {"rank": "states", "rank_by": "net_jobs", "order": "lowest", "limit": 2}
    first = await call_adapter(adapter, "growth.rank", options)
    assert [row["area_code"] for row in first.data["states"]] == ["TN", "CA"]
    assert (first.page.next_cursor, first.page.total) == ("2", 3)
    second = await call_adapter(adapter, "growth.rank", {**options, "offset": 2})
    assert [(row["rank"], row["area_code"]) for row in second.data["states"]] == [(3, "TX")]
    assert second.page.next_cursor is None
    past = await call_adapter(adapter, "growth.rank", {**options, "offset": 9})
    assert past.data["states"] == []
    assert "offset 9 is past its end" in past.data["note"]


async def test_a_withheld_county_is_shown_last_with_its_reason(adapter):
    result = await call_adapter(
        adapter, "growth.rank", {"rank": "counties", "industry": "Restaurants", "state": "texas"}
    )
    rows = result.data["counties"]
    # Row 999 holds locations tied to no county, and California is another state.
    assert [row["area_name"] for row in rows] == ["Harris County, TX", "Loving County, TX"]
    assert result.data["ranked_by"] == "new_locations"
    assert (rows[1]["new_locations"], rows[1]["rank"]) == (None, None)
    assert rows[1]["missing"] == {"new_locations": "withheld, too few firms"}
    assert "new_firms" not in rows[0]
    assert (rows[0]["naics"], rows[0]["industry"]) == ("72", "Accommodation and Food Services")
    note = result.data["note"]
    assert "Only whole sectors are published here, so Restaurants is read as all of" in note
    assert "Rows at the end with no rank, because Census gives no new_locations: 1." in note
    assert "New firms are not published for one industry in a county" in note
    assert result.primitives[1].value is None
    assert "new locations withheld" in result.primitives[1].title
    # It is not a small number, so it is not among the lowest either.
    options = {"rank": "counties", "industry": "72", "order": "lowest"}
    lowest = await call_adapter(adapter, "growth.rank", options)
    assert lowest.data["counties"][-1]["area_name"] == "Loving County, TX"


async def test_new_firms_of_one_industry_by_county_say_why_not(adapter):
    for rank_by in ("new_firms", "new_firm_share_percent"):
        options = {"rank": "counties", "industry": "23", "rank_by": rank_by}
        with pytest.raises(InvalidOptions, match="does not publish new firms for one industry"):
            await call_adapter(adapter, "growth.rank", options)
    result = await call_adapter(adapter, "growth.rank", {"rank": "counties"})
    assert result.data["ranked_by"] == "new_firms"
    assert [row["area_code"] for row in result.data["counties"]] == ["48301", "48201", "06037"]


async def test_percents_leave_out_small_places_and_say_how_many(adapter):
    options = {"rank": "industries", "county": "Harris, TX", "rank_by": "net_jobs_percent"}
    result = await call_adapter(adapter, "growth.rank", options)
    assert {row["naics"] for row in result.data["industries"]} == {"23", "72"}
    assert "Rows left out with under 100 published locations: 1." in result.data["note"]
    every = await call_adapter(adapter, "growth.rank", {**options, "min_locations": 0})
    last = every.data["industries"][-1]
    assert (last["naics"], last["locations"], last["rank"]) == ("31-33", 0, None)
    assert last["missing"] == {"net_jobs_percent": "no rate, nothing to divide by"}
    none = await call_adapter(adapter, "growth.rank", {**options, "min_locations": 1_000_000})
    assert "Nothing has 1,000,000 or more locations here" in none.data["note"]


async def test_metros_in_a_state_include_the_ones_that_cross_into_it(adapter):
    result = await call_adapter(
        adapter, "growth.rank", {"rank": "metros", "state": "WA", "industry": "72"}
    )
    assert [row["area_name"] for row in result.data["metros"]] == ["Portland-Vancouver, OR-WA"]
    assert "crosses into the state is counted whole" in result.data["note"]
    row = result.data["metros"][0]
    assert row["new_firms"] == cell("_msa_sec_fac", "firms", "2023", "38900", "72", "a) 0")
    everywhere = await call_adapter(adapter, "growth.rank", {"rank": "metros", "industry": "72"})
    zapata = everywhere.data["metros"][-1]
    assert (zapata["area_name"], zapata["new_firms"], zapata["rank"]) == ("Zapata, TX", None, None)
    assert zapata["missing"] == dict.fromkeys(
        ("new_firms", "new_firm_share_percent", "new_firm_jobs"), "withheld, too few firms"
    )


async def test_kinds_of_business_inside_one_industry(adapter):
    options = {"rank": "industries", "industry": "72", "rank_by": "locations"}
    result = await call_adapter(adapter, "growth.rank", options)
    assert [row["naics"] for row in result.data["industries"]] == ["7225", "7211"]
    assert result.data["industries"][1]["industry"] == "Traveler Accommodation"
    wide = await call_adapter(adapter, "growth.rank", {"rank": "industries", "year": 2010})
    assert {row["naics"] for row in wide.data["industries"]} == set(SECTORS)
    assert wide.data["year"] == 2010
    assert wide.data["industries"][0]["area_name"] == "United States"
    assert wide.primitives[0].identifiers == {"naics_code": "31-33"}


async def test_trend_gives_ten_years_and_the_change(adapter):
    result = await call_adapter(adapter, "growth.trend", {})
    rows, change = result.data["years"], result.data["change"]
    assert [row["year"] for row in rows] == list(range(2014, 2024))
    assert rows[1]["new_firms"] == cell("_fac", "firms", "2015", "a) 0")
    assert rows[1]["net_jobs"] == cell("", "net_job_creation", "2015")
    assert (change["from_year"], change["to_year"]) == (2014, 2023)
    assert (change["firms_change"], change["firms_change_percent"]) == (500, 25.0)
    assert (change["locations_change"], change["locations_change_percent"]) == (None, None)
    assert "one of the two numbers is withheld" in result.data["note"]
    assert result.primitives[1].metric == "net jobs"


async def test_trend_years_are_checked(adapter):
    options = {"metro": "Zapata", "from_year": 2006, "to_year": 2008}
    result = await call_adapter(adapter, "growth.trend", options)
    assert [row["year"] for row in result.data["years"]] == [2006, 2007, 2008]
    options = {"from_year": 2002, "to_year": 2004}
    result = await call_adapter(adapter, "growth.trend", options)
    assert [row["year"] for row in result.data["years"]] == [2004]
    assert "Census has no row for 2002, 2003." in result.data["note"]
    with pytest.raises(InvalidOptions, match="2025 is not published yet. The newest year is 2023"):
        await call_adapter(adapter, "growth.trend", {"to_year": 2025})
    with pytest.raises(InvalidOptions, match="newest year is 2023. Use an earlier from_year"):
        await call_adapter(adapter, "growth.trend", {"from_year": 2024})
    with pytest.raises(InvalidOptions, match="at most 30 years"):
        await call_adapter(adapter, "growth.trend", {"from_year": 1990})
    result = await call_adapter(adapter, "growth.trend", {"from_year": 1990, "to_year": 1995})
    assert (result.data["years"], result.data["change"]) == ([], {})
    assert "Census has no row for this place and industry in these years" in result.data["note"]


async def test_trend_of_one_industry_in_a_county_has_no_new_firms(adapter):
    options = {"county": "Harris", "state": "TX", "industry": "construction"}
    result = await call_adapter(adapter, "growth.trend", options)
    row = result.data["years"][0]
    assert (row["area_code"], row["naics"], "new_firms" in row) == ("48201", "23", False)
    assert row["jobs"] == cell("_st_cty_sec", "emp", "2014", "48", "201", "23")
    assert "new_firms_change" not in result.data["change"]
    assert "New firms are not published for one industry in a county" in result.data["note"]


async def test_the_whole_country_has_finer_industries_than_an_area(adapter):
    whole = await call_adapter(adapter, "growth.trend", {"industry": "restaurants"})
    assert whole.data["years"][0]["naics"] == "7225"
    assert "restaurants is read as Restaurants and Other" in whole.data["note"]
    state = await call_adapter(adapter, "growth.trend", {"industry": "7225", "state": "CA"})
    assert state.data["years"][0]["naics"] == "72"
    every = await call_adapter(adapter, "growth.trend", {"industry": "All industries"})
    assert every.data["years"][0]["naics"] is None
    part = await call_adapter(adapter, "growth.trend", {"industry": "32", "state": "CA"})
    assert part.data["years"][0]["naics"] == "31-33"


async def test_words_that_start_a_sector_name_mean_the_sector(adapter):
    result = await call_adapter(adapter, "growth.trend", {"industry": "food", "state": "CA"})
    assert result.data["years"][0]["naics"] == "72"
    result = await call_adapter(adapter, "growth.trend", {"industry": "the construction sector"})
    assert (result.data["count"], result.source_urls[0][-7:]) == (10, "sec.csv")
    for text in ("xyzzy", "111", "92"):
        with pytest.raises(InvalidOptions, match=f"No industry here fits {text}"):
            await call_adapter(adapter, "growth.trend", {"industry": text})


async def test_everyday_words_mean_the_whole_group(adapter):
    for text, digits, code in (
        ("insurance", 4, "524"),
        ("Insurance companies", 4, "524"),
        ("insurance", 2, "52"),
        ("insurance agencies", 4, "5242"),
        ("financial services", 4, "52"),
        ("contractors", 4, "23"),
        ("construction companies", 4, "23"),
        ("sports", 4, "71"),
        ("sports", 2, "71"),
    ):
        assert (await adapter._industry(text, digits)).code == code, text


async def test_the_note_says_how_the_words_were_read(adapter):
    async def note(text, digits=4):
        return (await adapter._industry(text, digits)).note

    named = "Insurance Carriers and Related Activities (524)"
    assert await note("insurance") == f"insurance is read as {named}."
    only = "Only whole sectors are published here, so insurance is read as all of"
    assert (await note("insurance", 2)).startswith(only)
    assert "722511 is read as all of Restaurants" in await note("722511")
    assert (await note("722"), await note("construction")) == ("", "")
    ignored = "These words are not part of the match: commercial, contractors."
    for digits in (4, 2):
        assert ignored in await note("commercial roofing contractors", digits)
    assert "not part of the match: dallas, contractors." in await note("Dallas roofing contractors")
    options = {"rank": "states", "industry": "commercial roofing contractors"}
    assert ignored in (await call_adapter(adapter, "growth.rank", options)).data["note"]


@pytest.mark.parametrize(
    ("typed", "place"),
    [
        ("restaurants in Texas", "Texas"),
        ("restaurants in TX", "TX"),
        ("restaurants, tx", "tx"),
        ("Georgia restaurants", "Georgia"),
        ("restaurants near Chicago", "Chicago"),
        ("restaurants in the Houston area", "Houston area"),
        ("restaurants in Temple", "Temple"),  # Also a word for a kind of business.
        ("7225 in West Virginia", "West Virginia"),
        ("all industries in Ohio", "Ohio"),
    ],
)
async def test_a_place_inside_industry_is_not_dropped(adapter, typed, place):
    for capability, options in {"growth.trend": {}, "growth.rank": {"rank": "states"}}.items():
        with pytest.raises(
            InvalidOptions, match=f'Take "{place}" out of industry. A place goes in'
        ):
            await call_adapter(adapter, capability, {**options, "industry": typed})


async def test_words_after_in_that_are_no_place_are_kept(adapter):
    for typed in ("restaurants in the US", "restaurants in the United States", "chefs, sushi"):
        assert (await adapter._industry(typed, 4)).code == "7225", typed
    assert (await adapter._industry("specialists in roofing", 4)).code == "2381"
    with pytest.raises(InvalidOptions, match="No industry here fits sector"):
        await adapter._industry("sector", 4)


async def test_answers_that_hold_agriculture_say_farms_are_left_out(adapter):
    for options, said in (
        ({"industry": "agriculture"}, True),
        ({"industry": "11"}, True),
        ({}, True),
        ({"industry": "construction"}, False),
    ):
        result = await call_adapter(adapter, "growth.trend", options)
        assert ("Farms, railroads," in result.data["note"]) is said, options
    result = await call_adapter(adapter, "growth.rank", {"rank": "industries"})
    assert "Farms, railroads," in result.data["note"]


async def test_profile_gives_ages_sizes_and_survival(adapter):
    result = await call_adapter(adapter, "firms.profile", {})
    data = result.data
    assert data["place_and_industry"]["area_name"] == "United States"
    assert [row["years_after_start"] for row in data["survival"]] == [1, 2, 3, 4, 5]
    first = data["survival"][0]
    started, still = cell("_fa", "firms", "2022", "a) 0"), cell("_fa", "firms", "2023", "b) 1")
    assert (first["started_in"], first["firms_started"]) == (2022, started)
    assert (first["firms_still_open"], first["still_open_percent"]) == (
        still,
        round(100 * still / started, 2),
    )
    hidden = data["survival"][1]
    assert (hidden["still_open_percent"], hidden["missing_reason"]) == (
        None,
        "withheld, data quality",
    )
    ages = [row["firm_age"] for row in data["ages"]]
    assert ages[:3] == ["under 1 year", "1 year", "2 years"]
    assert ages[-2:] == ["6 to 10 years", "started before 1977, exact age unknown"]
    # One age is withheld, so the published total of 2,500 firms is used.
    youngest, withheld = data["ages"][0], data["ages"][2]
    assert youngest["share_of_firms_percent"] == round(100 * youngest["firms"] / 2500, 2)
    assert withheld["share_of_firms_percent"] is None
    assert withheld["missing"]["share_of_firms_percent"] == "withheld, data quality"
    assert "uses the published total of firms" in data["note"]
    sizes = [row["firm_employees"] for row in data["sizes"]]
    assert sizes == ["1 to 4 employees", "1,000 to 2,499 employees", "10,000 or more employees"]
    assert sum(row["share_of_firms_percent"] for row in data["sizes"]) == pytest.approx(100, 0.001)
    assert data["sizes"][0]["closed_firm_jobs"] == cell("_fz", "firmdeath_emp", "2023", "a) 1 to 4")
    assert [url[-10:] for url in result.source_urls] == [
        "023_fa.csv",
        "023_fz.csv",
        "ds2023.csv",
    ]
    assert len({item.id for item in result.primitives}) == len(result.primitives) == 11


async def test_an_age_that_cannot_exist_yet_does_not_hide_the_shares(adapter):
    result = await call_adapter(adapter, "firms.profile", {"year": 2010})
    ages = result.data["ages"]
    total = sum(row["firms"] or 0 for row in ages)
    assert [row["share_of_firms_percent"] for row in ages[:-1]] == [
        round(100 * row["firms"] / total, 2) for row in ages[:-1]
    ]
    assert ages[-1]["share_of_firms_percent"] is None
    assert ages[-1]["missing"] == dict.fromkeys(
        ("firms", "share_of_firms_percent"), "cannot be measured here"
    )
    assert len(result.source_urls) == 2
    assert "uses the published total" not in result.data["note"]


async def test_a_withheld_total_is_the_reason_for_an_empty_share(adapter):
    options = {"metro": "Zapata", "industry": "manufacturing"}
    result = await call_adapter(adapter, "firms.profile", options)
    for row in result.data["ages"]:
        assert row["share_of_firms_percent"] is None
        assert row["missing"]["share_of_firms_percent"] == "withheld, too few firms"
    assert result.data["sizes"][0]["share_of_firms_percent"] is not None
    assert "uses the published total" not in result.data["note"]


async def test_profile_of_a_metro_says_why_survival_is_empty(adapter):
    metro = await call_adapter(adapter, "firms.profile", {"metro": "Houston"})
    assert metro.data["survival"] == []
    assert "groups firm ages 1 to 5 together" in metro.data["note"]
    assert [row["firm_age"] for row in metro.data["ages"]][1:4] == [
        "1 to 5 years",
        "6 to 10 years",
        "11 or more years",
    ]
    state = await call_adapter(adapter, "firms.profile", {"state": "TX", "industry": "72"})
    assert len(state.data["survival"]) == 5
    old = await call_adapter(adapter, "firms.profile", {"year": 2004})
    assert old.data["survival"] == []
    gone = await call_adapter(adapter, "firms.profile", {"year": 1990})
    assert gone.data["ages"] == []
    assert "Census has no row for this place and industry in this year" in gone.data["note"]
    with pytest.raises(InvalidOptions, match="only for all industries together"):
        await call_adapter(adapter, "firms.profile", {"county": "48201", "industry": "72"})


@pytest.mark.parametrize(
    ("typed", "code"),
    [
        ("harris county texas", "48201"),
        ("Harris, GA", "13145"),
        ("48301", "48301"),
        ("La Salle, IL", "17099"),
        ("Dona Ana", "35013"),
        ("Baltimore City", "24510"),
        ("Orleans parish louisiana", "22071"),
        ("DeSoto LA", "22031"),
        ("Juneau City and Borough", "02110"),
        ("Capitol Planning Region, CT", "09110"),
        ("carson city nv", "32510"),
        ("Yellowstone County, MT", "30111"),
        ("yellowstone mt", "30111"),
        ("L.A. County", "06037"),
        ("LA County, CA", "06037"),
        ("LA County, California", "06037"),
        ("LA", "06037"),
        ("SF", "06075"),
        ("Manhattan", "36061"),
    ],
)
async def test_a_county_is_found_however_it_is_spelled(adapter, typed, code):
    area = await adapter._area(business_dynamics.GrowthTrend(county=typed))
    assert (area.code, area.key) == (code, (code[:2], code[2:]))


async def test_a_metro_is_found_by_its_short_and_long_name(adapter):
    for typed in ("houston", "Houston, Texas", "Greater Houston metro area", "26420"):
        area = await adapter._area(business_dynamics.GrowthTrend(metro=typed))
        assert (area.code, area.name) == ("26420", "Houston, TX")
    for typed, code in {
        "Portland OR": "38900",
        "Billings, MT": "13740",
        "Billings MT metro area": "13740",
        "Mt. Vernon, WA": "34580",
        "Mt Vernon": "34580",
        "Rocky Mt, NC": "40580",
        "Rocky Mt": "40580",
        "Manhattan, KS": "31740",
        "New York City": "35620",
        "the Bay Area": "41860",
        "South Florida": "33100",
    }.items():
        area = await adapter._area(business_dynamics.GrowthTrend(metro=typed))
        assert area.code == code, typed


async def test_every_name_the_tables_print_is_read_back(adapter):
    for level in ("metro", "county"):
        for code, place in (await adapter._places(level)).items():
            area = await adapter._area(business_dynamics.GrowthTrend(**{level: place.name}))
            assert area.code == code, place.name


async def test_a_region_is_not_read_as_one_of_its_counties(adapter):
    for typed in ("NYC", "New York City", "New York City, NY", "Bay Area", "South Florida"):
        with pytest.raises(InvalidOptions, match="is a region and not one county. Use metro"):
            await adapter._area(business_dynamics.GrowthTrend(county=typed))
    with pytest.raises(InvalidOptions, match="Manhattan, KS is not a county"):
        await adapter._area(business_dynamics.GrowthTrend(county="Manhattan, KS"))
    # Boise City is in Ada County and not in Boise County.
    with pytest.raises(InvalidOptions, match="Boise City, ID is not a county"):
        await adapter._area(business_dynamics.GrowthTrend(county="Boise City, ID"))
    with pytest.raises(InvalidOptions, match="Manhattan is one county and not a metro area"):
        await adapter._area(business_dynamics.GrowthTrend(metro="Manhattan"))
    area = await adapter._area(business_dynamics.GrowthTrend(metro="Manhattan", state="KS"))
    assert area.code == "31740"


async def test_a_code_in_another_state_is_refused(adapter):
    for place in ({"metro": "26420"}, {"county": "48201"}):
        assert (await adapter._area(business_dynamics.GrowthTrend(**place, state="TX"))).code
        with pytest.raises(InvalidOptions, match=r"in California in these tables. \d+ is H.*, TX"):
            await adapter._area(business_dynamics.GrowthTrend(**place, state="CA"))


async def test_a_place_that_does_not_fit_gets_help(adapter):
    for county, words in {
        "Harris": r"fits more than one county: Harris County, TX \(48201\), Harris County, GA",
        "Harriss TX": "spelled almost the same: Harris County, TX. Harris County, GA",
        "Fairfield, CT": "Connecticut has planning regions here and not counties",
        "99999": "Use a name with its state, such as Travis, TX",
    }.items():
        with pytest.raises(InvalidOptions, match=words):
            await call_adapter(adapter, "growth.trend", {"county": county})
    with pytest.raises(InvalidOptions, match="is not a county in California in these tables"):
        await call_adapter(adapter, "growth.trend", {"county": "Harris", "state": "CA"})


@pytest.mark.parametrize(
    "text", ["West Virginia", "west virginia", "W.V.", "WV", " West  Virginia "]
)
def test_a_state_is_read_from_its_name_or_code(text):
    assert business_dynamics.GrowthTrend(state=text).state == "WV"
    assert business_dynamics._place_text("Mercer, West Virginia") == "Mercer, WV"
    assert business_dynamics._place_text("Washington, D.C.") == "Washington, DC"


@pytest.mark.parametrize(
    ("model", "options"),
    [
        ("GrowthRank", {}),
        ("GrowthRank", {"rank": "states", "state": "TX"}),
        ("GrowthRank", {"rank": "counties", "county": "48201"}),
        ("GrowthRank", {"rank": "counties", "industry_digits": 2}),
        ("GrowthRank", {"rank": "industries", "state": "TX", "industry_digits": 4}),
        ("GrowthRank", {"rank": "industries", "state": "TX", "industry": "72"}),
        ("GrowthRank", {"rank": "states", "limit": 101}),
        ("GrowthRank", {"rank": "states", "offset": 5001}),
        ("GrowthRank", {"rank": "states", "min_locations": 1_000_001}),
        ("GrowthRank", {"rank": "states", "year": 1977}),
        ("GrowthRank", {"rank": "states", "year": 2101}),
        ("GrowthTrend", {"state": "PR"}),
        ("GrowthTrend", {"metro": "Austin", "county": "Travis"}),
        ("GrowthTrend", {"from_year": 2010, "to_year": 2009}),
        ("GrowthTrend", {"sector": "72"}),
        ("FirmProfile", {"year": 1977}),
    ],
)
def test_options_that_cannot_work_are_refused(model, options):
    with pytest.raises(ValidationError):
        getattr(business_dynamics, model).model_validate(options)


async def test_a_large_table_is_searched_and_not_read_whole(adapter, census, large):
    result = await call_adapter(adapter, "growth.trend", {"metro": "Zapata", "industry": "72"})
    rows = result.data["years"]
    assert [row["year"] for row in rows] == list(range(2014, 2024))
    for row in rows:
        key = (str(row["year"]), "49820", "72")
        assert row["jobs"] == cell("_msa_sec", "emp", *key)
        if row["year"] < 2023:
            assert row["new_firms"] == cell("_msa_sec_fac", "firms", *key, "a) 0")
    name = "bds2023_msa_sec_fac.csv"
    asked = [(first, last) for file, first, last in census.asked if file == name]
    size = len(FILES[f"{TABLES}/2023/{name}"])
    assert sum(min(last, size) - first for first, last in asked) < size / 2
    # A search for the newest year, and then one or two reads for each other year.
    assert len(asked) < 30


@pytest.mark.parametrize("year", [2004, 2013, 2023])
async def test_a_search_finds_every_row_of_a_year(adapter, large, year):
    result = await call_adapter(
        adapter, "growth.rank", {"rank": "industries", "year": year, "metro": "26420"}
    )
    assert {row["naics"] for row in result.data["industries"]} == set(SECTORS)
    result = await call_adapter(
        adapter, "growth.rank", {"rank": "counties", "year": year, "industry": "23"}
    )
    assert {row["area_code"] for row in result.data["counties"]} == {"06037", "48201", "48301"}
    for row in result.data["counties"]:
        key = (str(year), row["area_code"][:2], row["area_code"][2:], "23")
        assert row["closed_firm_jobs"] == cell("_st_cty_sec", "firmdeath_emp", *key)


async def test_a_file_sent_whole_is_asked_for_again_in_parts(settings, census, monkeypatch):
    monkeypatch.setattr(business_dynamics, "_SMALL", 0)
    settings = settings.model_copy(update={"max_response_bytes": 70_000})
    http = HttpGateway(settings, transport=httpx.MockTransport(census), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]
    path = f"{TABLES}/2023/bds2023_msa_sec_fac.csv"
    assert len(FILES[path]) > 70_000
    census.whole = {path}
    result = await call_adapter(adapter, "growth.trend", {"metro": "26420", "industry": "72"})
    assert result.data["years"][0]["new_firms"] == cell(
        "_msa_sec_fac", "firms", "2014", "26420", "72", "a) 0"
    )
    assert {file for file, _, _ in census.asked if "msa_sec_fac" in file} == {
        "bds2023_msa_sec_fac.csv?part=0"
    }
    # A small file that is sent whole is simply used.
    census.whole = {f"{TABLES}/2023/bds2023_st.csv"}
    assert (await call_adapter(adapter, "growth.rank", {"rank": "states"})).data["total"] == 3
    fresh = build_adapters(settings, http)[0]
    census.whole = {path, f"{path}?part=0"}
    with pytest.raises(UpstreamError, match="did not send .* in parts. Try again in a minute"):
        await call_adapter(fresh, "growth.trend", {"metro": "26420", "industry": "72"})


async def test_a_file_that_changes_during_the_read_is_not_mixed(adapter, census, large):
    options = {"metro": "Zapata", "industry": "72"}
    await call_adapter(adapter, "growth.trend", options)
    census.dates[f"{TABLES}/2023/bds2023_msa_sec.csv"] = "Fri, 26 Sep 2025 11:47:11 GMT"
    with pytest.raises(UpstreamError, match="replaced .* during the read"):
        await call_adapter(adapter, "growth.trend", options)
    # The old copy is forgotten, so the next call works.
    result = await call_adapter(adapter, "growth.trend", options)
    assert result.data["file_date"] == "2025-09-26"


async def test_broken_files_are_errors_and_not_answers(adapter, census):
    path = f"{TABLES}/2023/bds2023_st.csv"
    census.files[path] = FILES[path].replace(b"estabs_entry,", b"births,")
    with pytest.raises(UpstreamError, match="no longer has the column estabs_entry"):
        await call_adapter(adapter, "growth.rank", {"rank": "states"})
    lines = FILES[path].splitlines(keepends=True)
    census.files[path] = b"".join([*lines[:-1], lines[-1].rpartition(b",")[0]])
    with pytest.raises(UpstreamError, match="wrong number of cells"):
        await call_adapter(adapter, "growth.rank", {"rank": "states"})
    census.files[path] = b"".join([lines[0], lines[-1], lines[-2], lines[-1]])
    adapter._memory = business_dynamics.Memory()
    with pytest.raises(UpstreamError, match="no longer sorts"):
        await call_adapter(adapter, "growth.trend", {"state": "TX"})
    # The last row may come without a line break.
    census.files[path] = FILES[path].rstrip(b"\n")
    adapter._memory = business_dynamics.Memory()
    assert (await call_adapter(adapter, "growth.rank", {"rank": "states"})).data["total"] == 3
    census.cut = True
    with pytest.raises(UpstreamError, match="cut short"):
        await call_adapter(adapter, "growth.rank", {"rank": "industries"})


async def test_an_outage_is_not_a_missing_release(adapter, census):
    census.status = 403
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, "growth.rank", {"rank": "states"})
    census.status = 200
    census.refused = "bds2024"
    with pytest.raises(UpstreamError, match="HTTP 403"):
        await call_adapter(adapter, "growth.rank", {"rank": "states"})
    census.refused = ""
    del census.files[f"{TABLES}/2023/bds2023.csv"]
    with pytest.raises(UpstreamError, match="no longer lists its yearly tables"):
        await call_adapter(adapter, "growth.rank", {"rank": "states"})


def test_the_catalog_entry_is_complete(adapter):
    description = adapter.describe()
    ids = {capability.id for capability in description.capabilities}
    assert (
        ids == adapter.primitive_capabilities() == {"growth.rank", "growth.trend", "firms.profile"}
    )
    assert description.license and description.attribution


async def test_a_changed_name_list_does_not_make_a_place_unknown(adapter, census):
    options = {"metro": "Houston, TX"}
    path = f"{ROOT}/technical-documentation/label_cbsa.csv"
    real = census.files[path]
    for page in (b"<html>Access denied</html>", b"code,title\n12420,Austin\n", b"cbsa,name\n"):
        census.files[path] = page
        with pytest.raises(UpstreamError, match="changed the layout"):
            await call_adapter(adapter, "firms.profile", options)
    # The bad list is not kept, so the next good one is read.
    census.files[path] = real
    await call_adapter(adapter, "firms.profile", options)
