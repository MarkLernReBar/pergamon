from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import (
    InvalidOptions,
    ResourceNotFound,
    UpstreamError,
    UpstreamRateLimited,
)
from pergamon.http import HttpGateway
from pergamon.providers import uk_company_lists
from pergamon.providers.uk_company_lists import build_adapters

EMPLOYERS, EMPLOYER = "employers.search", "employers.get"
TRADERS, TRADER = "traders.search", "traders.get"
COLUMNS = (
    "EmployerName EmployerId Address PostCode CompanyNumber SicCodes DiffMeanHourlyPercent "
    "DiffMedianHourlyPercent DiffMeanBonusPercent DiffMedianBonusPercent MaleBonusPercent "
    "FemaleBonusPercent MaleLowerQuartile FemaleLowerQuartile MaleLowerMiddleQuartile "
    "FemaleLowerMiddleQuartile MaleUpperMiddleQuartile FemaleUpperMiddleQuartile MaleTopQuartile "
    "FemaleTopQuartile CompanyLinkToGPGInfo ResponsiblePerson EmployerSize CurrentName "
    "SubmittedAfterTheDeadline DueDate DateSubmitted"
).split()


def employer(number: int, name: str, **changes: str) -> dict[str, str]:
    row = dict.fromkeys(COLUMNS, "10.0") | {
        "EmployerName": name,
        "CurrentName": name,
        "EmployerId": str(number),
        "Address": "1 Example Street, Leeds, West Yorkshire, England, LS1 1AA",
        "PostCode": "LS1 1AA",
        "CompanyNumber": f"{number:08}",
        "SicCodes": "62012",
        "CompanyLinkToGPGInfo": "https://example.org/pay-gap",
        "ResponsiblePerson": "Alex Sample (People Director (UK))",
        "EmployerSize": "250 to 499",
        "SubmittedAfterTheDeadline": "False",
        "DueDate": "2026/04/05 00:00:00",
        "DateSubmitted": "2026/03/27 13:34:41",
    }
    return row | changes


FILES: dict[int, list[dict[str, str]]] = {
    2023: [
        employer(1, "OLD EXAMPLE SOFTWARE LIMITED", DiffMedianHourlyPercent="12.5"),
        employer(9, "GONE AWAY EXAMPLE LTD"),
    ],
    2025: [
        employer(
            1,
            "OLD EXAMPLE SOFTWARE LIMITED",
            CurrentName="EXAMPLE SOFTWARE LIMITED",
            EmployerSize="1,000 to 4,999",
            DiffMedianHourlyPercent="7.25",
            DiffMeanBonusPercent="",
            MaleTopQuartile="60.5",
            FemaleTopQuartile="39.5",
        ),
        employer(
            2,
            "J.D. SAMPLE'S CAFÉS PLC",
            SicCodes="56101,\n1470",
            Address="Leeds Road, Wakefield, WF1 1AA",
            PostCode="WF1 1AA",
            DiffMedianHourlyPercent="30",
            SubmittedAfterTheDeadline="True",
        ),
        employer(
            3,
            "Example City Council",
            CompanyNumber="",
            SicCodes="1,\n84110",
            Address="Town Hall, Glasgow, G2 1AA",
            PostCode="G2 1AA",
            ResponsiblePerson="",
            DiffMedianHourlyPercent="",
            CompanyLinkToGPGInfo="",
            EmployerSize="20,000 or more",
        ),
        employer(4, "SAMPLE-COLA BOTTLING LTD", SicCodes="", CompanyNumber="SC016876"),
        employer(5, "Robin Example T/A Burger Sample", EmployerSize="Not Provided"),
        employer(
            6, "PORT EXAMPLE LTD", Address="Dock, Port Glasgow, PA14 1AA", PostCode="PA14 1AA"
        ),
        employer(7, "EXAMPLE SOFTWARE SERVICES LTD", SicCodes="62090", EmployerSize="500 to 999"),
    ],
    2026: [employer(2, "J.D. SAMPLE'S CAFÉS PLC", DateSubmitted="2026/12/01 09:00:00")],
}
COMMODITIES = {
    "04032011": "Yogurt, whether or not flavoured with fruit or coffee",
    "09": "Coffee, tea, mate and spices",
    "0901": "Coffee, whether or not roasted; coffee husks and skins",
    "09011100": "Coffee (excl. roasted and decaffeinated)",
    "09012100": "Roasted coffee (excl. decaffeinated)",
    "0902": "Tea, whether or not flavoured",
    "09021000": "Green tea",
    "210111": "Extracts of coffee",
    "21011100": "Extracts of coffee",
    "210112": "Preparations with a basis of coffee",
    "21011292": "Preparations with a basis of coffee",
    "84198120": "Percolators for making coffee (excl. domestic appliances)",
    "87120030": "Bicycles, not motorised, with ball bearings",
    "8712": "Bicycles and other cycles",
    "8802": "Powered aircraft e.g. helicopters and aeroplanes",
    "88021100": "Helicopters of an unladen weight <= 2000 kg",
    "88033010": "Other parts of helicopters for use in civil aircraft",
    "9999": None,
}
FIRMS = {
    1: ("EXAMPLE COFFEE LTD", "UNIT 1", "HARROGATE", "", "", "", "HG1 1AA"),
    2: ("SAMPLE-COLA (UK) LIMITED", "LEEDS ROAD", "WAKEFIELD", "", "", "", "WF1 1AA"),
    3: ("ROBIN EXAMPLE", "2 SAMPLE LANE", "LEEDS", "", "", "", "LS11 1AA"),
    4: ("SAMPLE GMBH", "HM REVENUE AND CUSTOMS", "RUBY HOUSE", "ABERDEEN", "", "", "AB10 1ZP"),
    5: ("EXAMPLE COFFEE HOLDINGS PLC", "3 EXAMPLE ST", "GLASGOW", "", "", None, "G2 1AA"),
    6: ("SELECT SAMPLE LTD", "4 EXAMPLE ST", "SUTTON", "", "", "", "SM1 1AA"),
}
FIELDS = ("CompanyName", *(f"Address{n}" for n in range(1, 6)), "PostCode")
# Trader, commodity, month and 1 for an import or 2 for an export.
TRADES = [
    *((1, 9011100, month, 1) for month in (201601, 202511, 202609, 202610)),
    (1, 9012100, 202610, 2),
    (1, 9, 202401, 1),
    (2, 87120030, 202610, 1),
    (2, 21011100, 202601, 1),
    (3, 9011100, 202609, 1),
    (3, 9011100, 202510, 1),
    *((4, 9011100, month, 1) for month in (202608, 202609, 202610)),
    (5, 9012100, 202512, 2),
    (6, 9021000, 202610, 1),
]
MONTHS = (
    "January February March April May June July August September October November December".split()
)


def _python(filter_text: str) -> str:
    """Turn the few filter forms this source accepts into Python."""
    text = filter_text.replace("Trader/", "")
    text = re.sub(r"contains\((\w+),('[^']*')\)", r"(\2.upper() in (\1 or '').upper())", text)
    text = re.sub(r"startswith\((\w+),('[^']*')\)", r"(\1 or '').startswith(\2)", text)
    for word, sign in ((" eq ", " == "), (" ne ", " != "), (" ge ", " >= "), (" le ", " <= ")):
        text = text.replace(word, sign)
    return text


class Publisher:
    """Both services, with made-up records."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, dict[str, str]]] = []
        self.urls: list[str] = []
        self.page_rows = 30_000
        self.reply: dict[str, httpx.Response] = {}
        self.columns = COLUMNS
        self.files = {year: list(rows) for year, rows in FILES.items()}
        self.commodities = dict(COMMODITIES)
        self.firms = dict(FIRMS)
        self.trades = list(TRADES)
        self.page = (
            "The most recent year for which the reporting deadlines have passed is\n"
            "<strong>2025 to 2026</strong>."
            + "".join(f'<a href="/viewing/download-data/{year}">CSV</a>' for year in FILES)
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.urls.append(str(request.url))
        for start, reply in self.reply.items():
            if path.startswith(start):
                return reply
        if request.url.host == "gender-pay-gap.service.gov.uk":
            return self._pay_gap(path)
        if "'LL'" in str(request.url):
            return httpx.Response(403, text="The requested URL was rejected.")  # all of Wales
        query = request.url.query.decode()
        assert len(query) <= 2_048, "the API refuses longer queries"
        parts = {key.lstrip("$"): value for key, value in parse_qsl(query, keep_blank_values=True)}
        self.queries.append((path.strip("/"), parts))
        if parts.get("filter", "").count("TraderId eq") > 20:
            return httpx.Response(400, text="The node count limit of 100 has been exceeded.")
        assert not re.search(r"\b(SELECT|UNION)\b|orderby| in \(", " ".join(parts.values()))
        rows = getattr(self, f"_{path.strip('/').lower()}")(parts)
        skip = int(parts.get("skip", 0))
        body: dict[str, Any] = {"value": rows[skip : skip + self.page_rows]}
        if len(rows) > skip + self.page_rows:
            body["@odata.nextLink"] = "https://api.uktradeinfo.com/next"
        return httpx.Response(200, json=body)

    def _pay_gap(self, path: str) -> httpx.Response:
        if path == "/viewing/download":
            return httpx.Response(200, text=self.page)
        out = io.StringIO()
        writer = csv.DictWriter(out, self.columns, quoting=csv.QUOTE_ALL, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(self.files[int(path.rsplit("/", 1)[1])])
        return httpx.Response(200, content=out.getvalue().encode("utf-8-sig"))

    def _commoditysearch(self, parts: dict[str, str]) -> list[dict[str, Any]]:
        return [{"CommoditySearchId": c, "Description": n} for c, n in self.commodities.items()]

    def _date(self, parts: dict[str, str]) -> list[dict[str, Any]]:
        return [{"MonthId": 202601 + n} for n in range(10)]

    def _firm(self, key: int) -> dict[str, Any]:
        return dict(zip(FIELDS, self.firms[key], strict=True))

    def _trader(self, parts: dict[str, str]) -> list[dict[str, Any]]:
        rows = [{"TraderId": key} | self._firm(key) for key in self.firms]
        return [row for row in rows if eval(_python(parts["filter"]), {}, row)]

    def _fitting(self, filter_text: str) -> list[dict[str, Any]]:
        names = ("TraderId", "CommodityId", "MonthId", "TradeTypeId")
        rows = [dict(zip(names, trade, strict=True)) for trade in self.trades]
        test = _python(filter_text)
        return [row for row in rows if eval(test, {}, row | self._firm(row["TraderId"]))]

    def _trade(self, parts: dict[str, str]) -> list[dict[str, Any]]:
        found = re.fullmatch(r"filter\((.*)\)/groupby\(\((.*?)\),aggregate\(.*\)\)", parts["apply"])
        assert found
        columns = [column for column in found[2].split(",") if "/" not in column]
        groups: dict[tuple[int, ...], list[int]] = defaultdict(list)
        for row in self._fitting(found[1]):
            groups[tuple(row[column] for column in columns)].append(row["MonthId"])
        out = []
        for key, months in groups.items():
            row = dict(zip(columns, key, strict=True))
            row |= {"n": len(months), "first": min(months), "last": max(months)}
            if "Trader/" in found[2]:
                row["Trader"] = self._firm(row["TraderId"])
            out.append(row)
        return out

    def _yearlytrade(self, parts: dict[str, str]) -> list[dict[str, Any]]:
        held: dict[tuple[int, int], dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
        for row in self._fitting(parts["filter"]):
            year, month = divmod(row["MonthId"], 100)
            text = f"{MONTHS[month - 1]} {year}"
            held[row["CommodityId"], year][row["TradeTypeId"]].insert(0, text)
        return [
            {
                "CommodityId": code,
                "ImportMonths": ",".join(kinds[1]) or None,
                "ExportMonths": ",".join(kinds[2]) or None,
            }
            for (code, _), kinds in held.items()
        ]


@pytest.fixture
def publisher() -> Publisher:
    return Publisher()


@pytest.fixture
def ask(settings: Settings, publisher: Publisher, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    http = HttpGateway(settings, transport=httpx.MockTransport(publisher), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]

    async def call(capability: str, **options: object):
        return await call_adapter(adapter, capability, options)

    return call


def names(result: Any, key: str = "employers") -> list[str]:
    return [row["name"] for row in result.data[key]]


def ids(result: Any) -> list[int]:
    return [row["trader_id"] for row in result.data["traders"]]


# Employers


async def test_an_employer_has_every_published_field(ask) -> None:
    result = await ask(EMPLOYERS, name="Example Software Ltd", limit=1)
    row = result.data["employers"][0]
    assert row == {
        "name": "EXAMPLE SOFTWARE LIMITED",
        "name_when_reported": "OLD EXAMPLE SOFTWARE LIMITED",
        "note": None,
        "employer_id": 1,
        "company_number": "00000001",
        "address": "1 Example Street, Leeds, West Yorkshire, England, LS1 1AA",
        "postcode": "LS1 1AA",
        "sic_codes": ["62012"],
        "industries": ["Software and IT services"],
        "url": "https://gender-pay-gap.service.gov.uk/employers/1",
        "reporting_year": "2025 to 2026",
        "size": "1,000 to 4,999",
        "median_hourly_pay_gap_percent": 7.25,
        "mean_hourly_pay_gap_percent": 10.0,
        "median_bonus_gap_percent": 10.0,
        "mean_bonus_gap_percent": None,
        "men_paid_bonus_percent": 10.0,
        "women_paid_bonus_percent": 10.0,
        "highest_paid_quarter_percent": {"men": 60.5, "women": 39.5},
        "upper_middle_quarter_percent": {"men": 10.0, "women": 10.0},
        "lower_middle_quarter_percent": {"men": 10.0, "women": 10.0},
        "lowest_paid_quarter_percent": {"men": 10.0, "women": 10.0},
        "responsible_person": {
            "name": "Alex Sample",
            "job_title": "People Director (UK)",
            "note": uk_company_lists._SIGNER_LABEL,
        },
        "statement_url": "https://example.org/pay-gap",
        "submitted": "2026-03-27T13:34:41",
        "deadline": "2026-04-05",
        "submitted_late": False,
    }
    assert result.source_urls[1].endswith("/viewing/download-data/2025")
    assert "Open Government Licence v3.0" in result.license
    item = result.primitives[0]
    assert item.identifiers == {"employer_id": "1", "uk_company_number": "00000001"}
    assert item.summary == "1,000 to 4,999 employees"


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("jd samples cafes", ["J.D. SAMPLE'S CAFÉS PLC"]),
        ("J D Sample", ["J.D. SAMPLE'S CAFÉS PLC"]),
        ("samplecola", ["SAMPLE-COLA BOTTLING LTD"]),
        ("The Sample Cola Company", ["SAMPLE-COLA BOTTLING LTD"]),
        ("old example software", ["EXAMPLE SOFTWARE LIMITED"]),
        ("software example", ["EXAMPLE SOFTWARE LIMITED", "EXAMPLE SOFTWARE SERVICES LTD"]),
    ],
)
async def test_employer_names_match_however_they_are_typed(ask, typed, found) -> None:
    assert names(await ask(EMPLOYERS, name=typed)) == found


@pytest.mark.parametrize("typed", ["Co-op", "coop", "Co op", "CO-OPERATIVE", "the cooperative"])
async def test_a_co_op_is_not_any_firm_with_op_in_its_name(ask, publisher, typed) -> None:
    publisher.files[2025] += [
        employer(10, "O.P. SAMPLES LIMITED"),
        employer(11, "THE SAMPLETOWN CO-OPERATIVE LIMITED"),
        employer(12, "CO-OP EXAMPLE LTD"),
    ]
    found = names(await ask(EMPLOYERS, name=typed))
    assert found == ["CO-OP EXAMPLE LTD", "THE SAMPLETOWN CO-OPERATIVE LIMITED"]


async def test_uk_in_a_name_tells_two_employers_apart(ask, publisher) -> None:
    publisher.files[2025] += [
        employer(10, "SAMPLE BANK PLC"),
        employer(11, "SAMPLE BANK (UK) PLC"),
    ]
    for typed, found in (("Sample Bank UK plc", 11), ("Sample Bank", 10)):
        assert (await ask(EMPLOYER, name=typed)).data["employer"]["employer_id"] == found


async def test_the_closest_name_comes_before_a_larger_employer(ask) -> None:
    found = names(await ask(EMPLOYERS, name="example software services"))
    assert found == ["EXAMPLE SOFTWARE SERVICES LTD"]
    assert names(await ask(EMPLOYERS, name="sample"))[0] == "SAMPLE-COLA BOTTLING LTD"
    ranked = names(await ask(EMPLOYERS, name="example"))
    assert ranked[0] == "Example City Council"
    assert ranked[-2:] == ["PORT EXAMPLE LTD", "Robin Example T/A Burger Sample"]


@pytest.mark.parametrize(
    ("industry", "count", "read"),
    [
        ("software", 4, "SIC codes that start with 62, 582"),
        ("restaurants", 1, "SIC codes that start with 561"),
        ("busy restaurants", 1, "read as restaurant"),
        ("clothing manufacturing", 0, "SIC codes that start with 14"),
        ("public sector", 1, "read as public sector, which the service marks with code 1."),
        ("1", 1, "read as SIC code 1."),
        ("6201", 3, "read as SIC code 6201."),
        ("01470", 1, "read as SIC code 01470."),
    ],
)
async def test_industry_words_and_codes(ask, industry, count, read) -> None:
    result = await ask(EMPLOYERS, industry=industry)
    assert result.data["total"] == count
    assert read in result.data["note"]
    assert "1 employers list no industry" in result.data["note"]


async def test_an_unknown_industry_offers_close_words(ask) -> None:
    with pytest.raises(InvalidOptions, match="Try restaurant"):
        await ask(EMPLOYERS, industry="restraunts")
    with pytest.raises(InvalidOptions, match="2 to 5 digits"):
        await ask(EMPLOYERS, industry="621234")
    with pytest.raises(InvalidOptions, match="No industry is known for and the"):
        await ask(EMPLOYERS, industry="and the")


async def test_the_public_sector_holds_no_manufacturers(ask, publisher) -> None:
    publisher.files[2025].append(employer(10, "SAMPLE BAKERS PLC", SicCodes="10710,\n47240"))
    for typed in ("public sector", "1"):
        assert names(await ask(EMPLOYERS, industry=typed)) == ["Example City Council"]
    assert names(await ask(EMPLOYERS, industry="bakery")) == ["SAMPLE BAKERS PLC"]


PLACES = {
    11: ("High Street, Tunbridge Wells, Kent, TN1 1AA", "TN1 1AA"),
    12: ("Market Street, Wells, Somerset, BA5 1AA", "BA5 1AA"),
    13: ("40 High Street, Street, Somerset, BA16 1AA", "BA16 1AA"),
    14: ("1 Dock Road, Kingston-upon-Hull, HU1 1AA", "HU1 1AA"),
    15: ("2 Dock Road, Hull, HU2 1AA", "HU2 1AA"),
    31: ("8, West Street, Wells-next-the-Sea, Norfolk, NR23 1AA", "NR23 1AA"),
    16: ("Abbey Mill Lane, St. Albans, Hertfordshire, AL1 1AA", "AL1 1AA"),
    17: ("Mill Lane, Ashford, Kent, TN23 1AA", "TN23 1AA"),
    18: ("Church Road, Ashford, TN24 1AA", "TN24 1AA"),
    19: ("Church Road, Ashford, Middlesex, TW15 1AA", "TW15 1AA"),
    20: ("5 Sample Lane, Greater London, NW1 1AA", "NW1 1AA"),
    21: ("Floor 2 Hackney London, E8 1AA", "E8 1AA"),
    22: ("Quay Side, Newcastle upon Tyne, Tyne & Wear, NE1 1AA", "NE1 1AA"),
    23: ("Quay Side, Newcastle, Tyne and Wear, NE1 1AA", "NE1 1AA"),
    24: ("Castle Lane, Belfast, BT1 1AA", "BT1 1AA"),
    25: ("Bank Lane, London, EC2A 1AA", "EC2A 1AA"),
    26: ("Bank Lane, London, E1 1AA", "E1 1AA"),
    27: ("Mill Road, Wakefield, Yorkshire, WF1 1AA", "WF1 1AA"),
    28: ("Mill Road, Doncaster, South Yorkshire, DN1 1AA", "DN1 1AA"),
    29: ("Mill Road, Durham, DH1 1AA", "DH1 1AA"),
    30: ("Mill Road, Darlington, Co. Durham, DL1 1AA", "DL1 1AA"),
}


@pytest.mark.parametrize(
    ("place", "found"),
    [
        ("Wells", [12]),  # not Tunbridge Wells
        ("Tunbridge Wells", [11]),
        ("Street", [13]),  # not every High Street
        ("Hull", [14, 15]),
        ("Kingston upon Hull", [14, 15]),
        ("Saint Albans", [16]),
        ("St Albans", [16]),
        ("Ashford", [17, 18, 19]),
        ("Ashford, Kent", [17, 18]),  # the county may be left out, but it is not Middlesex
        ("Greater London", [20, 21, 25, 26]),
        ("London", [20, 21, 25, 26]),
        ("City of London", [25]),
        ("Newcastle", [22, 23]),
        ("Newcastle upon Tyne", [22, 23]),
        ("Tyne and Wear", [22, 23]),
        ("Yorkshire", [27, 28]),
        ("South Yorkshire", [28]),
        ("Durham", [29, 30]),
        ("County Durham", [30]),
        ("N. Ireland", [24]),
        ("Belfast, Northern Ireland", [24]),
    ],
)
async def test_a_place_can_be_written_in_many_ways(ask, publisher, place, found) -> None:
    publisher.files[2025] = [
        employer(key, f"FIRM {key} LTD", Address=address, PostCode=postcode)
        for key, (address, postcode) in PLACES.items()
    ]
    result = await ask(EMPLOYERS, place=place)
    assert sorted(row["employer_id"] for row in result.data["employers"]) == found


async def test_a_place_says_how_it_was_compared(ask, publisher) -> None:
    town = await ask(EMPLOYERS, place="Leeds")
    assert "firms that leave out the town or county are missed" in town.data["note"]
    nation = await ask(EMPLOYERS, place="Wales")
    assert "The place was read as postcode areas CF, LD, LL, NP, SA" in nation.data["note"]
    assert "are missed" not in (await ask(EMPLOYERS, place="LS1")).data["note"]
    for wide in ("England", "UK", "U.K.", "Great Britain"):
        for capability in (EMPLOYERS, TRADERS):
            with pytest.raises(InvalidOptions, match="is too wide"):
                await ask(capability, place=wide)


@pytest.mark.parametrize(
    ("place", "found"),
    [
        ("Leeds", [1, 7, 4, 5]),  # not the firm on Leeds Road
        ("leeds, west yorkshire", [1, 7, 4, 5]),
        ("Yorkshire", [1, 7, 4, 5]),
        ("Glasgow", [3]),  # not Port Glasgow
        ("Scotland", [3, 6]),
        ("G", [3]),
        ("LS1", [1, 7, 4, 5]),
        ("LS", [1, 7, 4, 5]),
        ("ls1 1aa", [1, 7, 4, 5]),
        ("L", []),
        ("LS11", []),
    ],
)
async def test_place_is_a_town_a_nation_or_a_postcode(ask, place, found) -> None:
    result = await ask(EMPLOYERS, place=place)
    assert [row["employer_id"] for row in result.data["employers"]] == found


async def test_size_gap_and_late_filters_and_order(ask) -> None:
    large = await ask(EMPLOYERS, size=["1000_4999", "20000_plus"])
    assert names(large) == ["Example City Council", "EXAMPLE SOFTWARE LIMITED"]
    wide = await ask(EMPLOYERS, min_median_gap=10, sort="gap", limit=2)
    assert [row["median_hourly_pay_gap_percent"] for row in wide.data["employers"]] == [30.0, 10.0]
    assert wide.data["total"] == 5
    # An employer without a figure never fits a gap.
    assert (await ask(EMPLOYERS, min_median_gap=-1000)).data["total"] == 6
    assert names(await ask(EMPLOYERS, submitted_late=True)) == ["J.D. SAMPLE'S CAFÉS PLC"]
    assert (await ask(EMPLOYERS, submitted_late=False)).data["total"] == 6
    assert names(await ask(EMPLOYERS, sort="name"))[0] == "EXAMPLE CITY COUNCIL".title()


async def test_employer_pages(ask) -> None:
    first = await ask(EMPLOYERS, limit=3)
    assert (first.page.next_cursor, first.page.total) == ("3", 7)
    last = await ask(EMPLOYERS, limit=3, offset=6)
    assert (last.data["count"], last.page.next_cursor) == (1, None)
    past = await ask(EMPLOYERS, offset=50)
    assert "offset is past the last of 7 employers" in past.data["note"]


async def test_unusual_employers(ask) -> None:
    rows = {row["employer_id"]: row for row in (await ask(EMPLOYERS)).data["employers"]}
    assert rows[3]["industries"] == ["Public sector", "Public administration and defence"]
    assert rows[3]["company_number"] is None
    assert rows[3]["responsible_person"] is None
    assert rows[3]["statement_url"] is None
    assert rows[2]["sic_codes"] == ["56101", "01470"]
    assert rows[5]["note"] == uk_company_lists._BRAND_LABEL
    assert rows[5]["size"] is None


async def test_an_open_year_says_that_reports_are_missing(ask) -> None:
    result = await ask(EMPLOYERS, year=2026)
    assert result.data["reporting_year"] == "2026 to 2027"
    assert "Its deadline has not passed" in result.data["note"]
    with pytest.raises(InvalidOptions, match="2023 to 2026"):
        await ask(EMPLOYERS, year=2024)


async def test_an_empty_employer_answer_says_why(ask) -> None:
    result = await ask(EMPLOYERS, industry="software", place="Glasgow")
    assert "industry fits 4, place fits 1" in result.data["note"]
    gone = await ask(EMPLOYERS, name="gone away")
    assert "Other years have a report from GONE AWAY EXAMPLE LTD in 2023" in gone.data["note"]
    never = await ask(EMPLOYERS, name="Sampel Cola")
    assert "No other year has this name" in never.data["note"]
    assert "Names that look close: SAMPLE-COLA BOTTLING LTD" in never.data["note"]


async def test_one_employer_over_the_years(ask) -> None:
    data = (await ask(EMPLOYER, company_number="1")).data
    assert data["employer"]["name"] == "EXAMPLE SOFTWARE LIMITED"
    assert data["employer"]["size"] == "1,000 to 4,999"
    assert data["employer"]["size_reported_for"] == "2025 to 2026"
    assert [row["reporting_year"] for row in data["reports"]] == ["2025 to 2026", "2023 to 2024"]
    assert data["changes"]["since_first_report"]["size_from"] == "250 to 499"
    assert data["changes"]["since_previous_report"]["median_hourly_pay_gap"] == {
        "from_year": "2023 to 2024",
        "from": 12.5,
        "to_year": "2025 to 2026",
        "to": 7.25,
        "change_in_points": -5.25,
    }


async def test_employer_is_found_by_any_key(ask) -> None:
    assert (await ask(EMPLOYER, company_number="sc16876")).data["employer"]["employer_id"] == 4
    assert (await ask(EMPLOYER, employer_id=3)).data["employer"]["employer_id"] == 3
    cafe = (await ask(EMPLOYER, name="JD Samples Cafes")).data
    assert [row["reporting_year"] for row in cafe["reports"]] == ["2026 to 2027", "2025 to 2026"]
    assert "There is no report for 2023 to 2024" in cafe["note"]
    close = (await ask(EMPLOYER, name="example software")).data
    assert close["employer"]["employer_id"] == 1
    assert "EXAMPLE SOFTWARE SERVICES LTD (employer_id 7)" in close["note"]


async def test_employer_from_year(ask) -> None:
    data = (await ask(EMPLOYER, employer_id=1, from_year=2024)).data
    assert data["count"] == 1
    assert data["changes"] == (await ask(EMPLOYER, employer_id=1)).data["changes"]
    assert data["changes"]["since_first_report"]["size_from"] == "250 to 499"
    assert (await ask(EMPLOYER, employer_id=7)).data["changes"] is None
    old = (await ask(EMPLOYER, employer_id=9, from_year=2025)).data
    assert old["reports"] == []
    assert "The last report is for 2023 to 2024, before from_year" in old["note"]
    assert "The size and address are from 2023 to 2024" in old["note"]


async def test_missing_and_doubtful_employers(ask) -> None:
    with pytest.raises(ResourceNotFound, match="fewer than 250 staff"):
        await ask(EMPLOYER, employer_id=77)
    for nothing in ("0", "00000000", "SC000"):  # the city council has no number
        with pytest.raises(ResourceNotFound, match="is not a company number"):
            await ask(EMPLOYER, company_number=nothing)
    with pytest.raises(ResourceNotFound, match="look close: SAMPLE-COLA"):
        await ask(EMPLOYER, name="sampel cola")
    with pytest.raises(InvalidOptions, match=r"employer_id 3\).*employer_id 7"):
        await ask(EMPLOYER, name="example")


async def test_a_changed_pay_gap_service_is_reported(ask, publisher) -> None:
    publisher.columns = COLUMNS[:-1]
    with pytest.raises(UpstreamError, match="DateSubmitted"):
        await ask(EMPLOYERS)
    publisher.page = "nothing"
    with pytest.raises(UpstreamError):
        await ask(EMPLOYER, employer_id=1)


async def test_a_lost_download_page_is_reported(ask, publisher) -> None:
    publisher.page = "nothing"
    with pytest.raises(UpstreamError, match="no longer lists"):
        await ask(EMPLOYERS)


async def test_files_are_kept(ask, publisher) -> None:
    await ask(EMPLOYERS)
    await ask(EMPLOYERS, name="example")
    assert len(publisher.urls) == 2


# Traders


async def test_importers_of_a_product(ask) -> None:
    result = await ask(TRADERS, product="coffee", direction="import")
    data = result.data
    assert ids(result) == [1, 3, 2]  # equal counts, so the later trade is first
    assert data["period"] == "2025-11 to 2026-10"
    assert [code["code"] for code in data["codes_used"]] == ["0901", "210111", "210112"]
    assert [code["code"] for code in data["other_codes_that_mention_it"]] == [
        "04032011",
        "84198120",
    ]
    assert data["traders"][0] == {
        "trader_id": 1,
        "name": "EXAMPLE COFFEE LTD",
        "address": "UNIT 1, HARROGATE",
        "postcode": "HG1 1AA",
        "note": None,
        "url": "https://api.uktradeinfo.com/Trader?$filter=TraderId%20eq%201",
        "imports": {"first_month": "2016-01", "last_month": "2026-10", "products": 1},
        "exports": None,
        "products": [
            {
                "code": "09011100",
                "name": "Coffee (excl. roasted and decaffeinated)",
                "imported": {"first_month": "2016-01", "last_month": "2026-10", "months": 4},
                "exported": None,
            }
        ],
        "products_total": 1,
        "monthly_records_in_period": 3,
    }
    assert "no value, weight or country" in data["note"]
    assert "under its own office address were left out" in data["note"]
    assert "most of its content" in result.license
    assert result.primitives[0].identifiers == {"hmrc_trader_id": "1"}
    assert all(url.startswith("https://api.uktradeinfo.com/Trade") for url in result.source_urls)


async def test_exporters_and_both(ask) -> None:
    assert ids(await ask(TRADERS, product="coffee", direction="export")) == [1, 5]
    both = await ask(TRADERS, product="coffee")
    assert ids(both) == [1, 3, 2, 5]
    assert both.data["traders"][0]["exports"]["products"] == 1
    assert both.data["traders"][0]["products_total"] == 2


async def test_labels_for_people_and_the_tax_office(ask) -> None:
    result = await ask(TRADERS, commodity_code="0901", include_tax_office_addresses=True)
    notes = {row["trader_id"]: row["note"] for row in result.data["traders"]}
    assert notes[3] == uk_company_lists._PERSON_LABEL
    assert notes[4] == uk_company_lists._TAX_OFFICE_LABEL
    assert notes[1] is notes[5] is None
    assert "were left out" not in result.data["note"]


async def test_months_reach_further_back(ask) -> None:
    count = {
        months: next(
            row["monthly_records_in_period"]
            for row in (await ask(TRADERS, commodity_code="0901", months=months)).data["traders"]
            if row["trader_id"] == 3
        )
        for months in (2, 12, 13)
    }
    assert count == {2: 1, 12: 1, 13: 2}
    assert ids(await ask(TRADERS, commodity_code="0901", months=1)) == [1]
    long = await ask(TRADERS, commodity_code="0901", months=240)
    assert long.data["period"] == "2016-01 to 2026-10"


@pytest.mark.parametrize(
    ("place", "found"),
    [
        ("Harrogate", [1]),
        ("HG1", [1]),
        ("HG11AA", [1]),
        ("Leeds", [3]),  # not the firm on Leeds Road
        ("LS1", []),
        ("Scotland", [5]),
        ("Aberdeen", []),
    ],
)
async def test_traders_by_place(ask, place, found) -> None:
    assert ids(await ask(TRADERS, place=place, months=12)) == found


@pytest.mark.parametrize("place", ["M17FS", "m1 7fs", "M1"])
async def test_a_full_postcode_needs_no_space(ask, publisher, place) -> None:
    publisher.firms[10] = ("SAMPLE TOOLS LTD", "1 SAMPLE PARK", "MANCHESTER", "", "", "", "M1 7FS")
    publisher.trades.append((10, 9011100, 202610, 1))
    assert ids(await ask(TRADERS, place=place)) == [10]


async def test_a_trader_in_a_town_that_shares_a_name(ask, publisher) -> None:
    for key, town, postcode in ((10, "TUNBRIDGE WELLS", "TN1 1AA"), (11, "WELLS", "BA5 1AA")):
        publisher.firms[key] = (f"FIRM {key} LTD", "9 HIGH STREET", town, "", "", "", postcode)
        publisher.trades.append((key, 9011100, 202610, 1))
    publisher.firms[12] = ("FIRM 12 LTD", "9 HIGH ROAD", "STREET", "", "", "", "BA16 1AA")
    publisher.trades.append((12, 9011100, 202610, 1))
    assert ids(await ask(TRADERS, place="Wells")) == [11]
    assert ids(await ask(TRADERS, place="Street")) == [12]


@pytest.mark.parametrize("place", ["Kings Lynn", "King's Lynn", "Co. Sampleshire"])
async def test_a_trader_place_can_be_written_in_many_ways(ask, publisher, place) -> None:
    town, county = "KING'S LYNN", "SAMPLESHIRE" if "Lynn" in place else "COUNTY SAMPLESHIRE"
    publisher.firms[10] = ("FIRM 10 LTD", "9 HIGH ROAD", town, county, "", "", "PE30 1AA")
    publisher.trades.append((10, 9011100, 202610, 1))
    assert ids(await ask(TRADERS, place=place)) == [10]


async def test_all_of_wales_is_refused_before_hmrc_does(ask, publisher) -> None:
    with pytest.raises(InvalidOptions, match="Use one postcode area, such as CF"):
        await ask(TRADERS, place="Wales", product="coffee")
    assert publisher.urls == []
    assert (await ask(TRADERS, place="CF")).data["total"] == 0


async def test_only_a_place_reads_three_months(ask, publisher) -> None:
    alone = await ask(TRADERS, place="Glasgow")
    assert alone.data["period"] == "2026-08 to 2026-10"
    assert "3 months are read" in alone.data["note"]
    assert (alone.data["total"], "Raise months" in alone.data["note"]) == (0, True)
    for more in ({"months": 12}, {"product": "coffee"}):
        wider = await ask(TRADERS, place="Glasgow", **more)
        assert (ids(wider), wider.data["period"]) == ([5], "2025-11 to 2026-10")
        assert "3 months are read" not in wider.data["note"]


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("Example Coffee", [1, 5]),
        ("example coffee limited", [1, 5]),
        ("Sample Cola", [2]),
        ("samplecola", [2]),
        ("Select Sample", [6]),  # HMRC refuses the word select
        ("Sample", [4, 2, 6]),
    ],
)
async def test_trader_names_match_however_they_are_typed(ask, typed, found) -> None:
    result = await ask(TRADERS, name=typed)
    assert ids(result) == found
    assert result.data["period"] == "2016-01 to 2026-10"


MORE_FIRMS = {
    10: "O'SAMPLE EUROPE BV",
    11: "OSAMPLE LTD",
    12: "D'EXAMPLO UK LIMITED",
    13: "ADVANCED SAMPLING SUPPLIES LIMITE D",
    14: "SAMPLING SUPPLY LTD",
    15: "TESTCOLA LTD",
    16: "TEST-COLA (BOTTLING) LTD",
    17: "CO-OPERATIVE SAMPLE GROUP LTD",
    18: "OP SOFTWARE LIMITED",
    19: "SHENZHEN SAMPLE YOU XIAN GONG SI",
}


@pytest.fixture
def more_firms(publisher: Publisher) -> None:
    for key, name in MORE_FIRMS.items():
        publisher.firms[key] = (name, "1 EXAMPLE ST", "SUTTON", "", "", "", "SM1 1AA")
        publisher.trades.append((key, 9011100, 202610, 1))


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("O'Sample", {10, 11}),
        ("O’Sample", {10, 11}),
        ("osample", {10, 11}),
        ("D'Éxamplo", {12}),
        ("dexamplo uk ltd", {12}),
        ("Sampling Supplies", {13, 14}),
        ("sampling supply", {13, 14}),
        ("Testcola", {15, 16}),
        ("Test Cola", {15, 16}),
        ("Co-op", {17}),
        ("Cooperative", {17}),
    ],
)
async def test_every_spelling_of_a_trader_is_found(ask, more_firms, typed, found) -> None:
    assert set(ids(await ask(TRADERS, name=typed))) == found


async def test_names_that_two_filters_find_are_asked_by_both(ask, more_firms, monkeypatch) -> None:
    monkeypatch.setattr(uk_company_lists, "_MAX_NAMED", 1)
    assert set(ids(await ask(TRADERS, name="Testcola"))) == {15, 16}


async def test_a_broken_company_ending_is_not_a_person(ask, more_firms) -> None:
    rows = (await ask(TRADERS, name="sample")).data["traders"]
    rows += (await ask(TRADERS, name="advanced sampling")).data["traders"]
    notes = {row["trader_id"]: row["note"] for row in rows}
    assert notes[13] is notes[19] is None
    assert (await ask(TRADER, name="Advanced Sampling Supplies Ltd")).data["total"] == 1
    assert uk_company_lists._is_firm("SAMPLE & EXAMPLE P L C")
    assert not uk_company_lists._is_firm("ROBIN EXAMPLE")


async def test_names_are_asked_in_groups(ask, publisher, monkeypatch) -> None:
    monkeypatch.setattr(uk_company_lists, "_NAMES_AT_ONCE", 1)
    monkeypatch.setattr(uk_company_lists, "_TRADERS_AT_ONCE", 2)
    result = await ask(TRADERS, name="Example Coffee")
    assert ids(result) == [1, 5]
    assert [row["monthly_records_in_period"] for row in result.data["traders"]] == [6, 1]


async def test_forty_firms_fit_on_a_page(ask, publisher) -> None:
    for key in range(100, 170):
        publisher.firms[key] = (f"SAMPLE {key} LTD", "1 EXAMPLE ST", "", "", "", "", "SM1 1AA")
        publisher.trades.append((key, 9011100, 202610, 1))
    result = await ask(TRADERS, name="sample", limit=40, offset=1)
    assert (result.data["count"], result.data["total"]) == (40, 73)
    assert len({row["trader_id"] for row in result.data["traders"]}) == 40


async def test_a_long_list_of_names_is_asked_by_name(ask, publisher, monkeypatch) -> None:
    monkeypatch.setattr(uk_company_lists, "_MAX_NAMED", 1)
    long = await ask(TRADERS, name="Example Coffee")
    assert (ids(long), long.data["period"]) == ([1, 5], "2025-11 to 2026-10")
    assert "2 traders have this name, so only those with trade in the newest" in long.data["note"]
    every = await ask(TRADERS, name="Example Coffee", months=240)
    assert every.data["period"] == "2016-01 to 2026-10"
    assert any("Trader/CompanyName,'EXAMPL" in q.get("apply", "") for _, q in publisher.queries)


async def test_a_product_word_picks_the_item_and_not_its_parts(ask) -> None:
    async def codes(product: str) -> tuple[list[str], str]:
        data = (await ask(TRADERS, product=product)).data
        return [code["code"] for code in data["codes_used"]], data["why_these_codes"]

    assert (await codes("helicopters"))[0] == ["8802"]
    assert (await codes("green teas"))[0] == ["09021000"]
    assert (await codes("yogurt with coffee"))[0] == ["04032011"]
    assert "Check codes_used" in (await codes("green teas"))[1]
    assert await codes("speciality coffee beans") == (
        ["0901", "210111", "210112"],
        "No code names speciality coffee beans, so coffee was used.",
    )
    with pytest.raises(InvalidOptions, match="Try bicycle"):
        await ask(TRADERS, product="bycicle")


async def test_a_product_is_not_what_its_description_leaves_out(ask, publisher) -> None:
    publisher.commodities |= {
        "0401": "Milk and cream, not concentrated nor containing added syrup",
        "04011000": "Milk and cream, not containing added syrup",
        "1702": "Syrups and caramel",
        "17029000": "Syrups and caramel",
        "1704": "Confectionery not containing cocoa, incl. white chocolate",
        "17041000": "Chewing gum",
        "1801": "Cocoa beans",
        "18010000": "Cocoa beans",
    }

    async def codes(product: str) -> list[str]:
        used = (await ask(TRADERS, product=product)).data["codes_used"]
        return [code["code"] for code in used]

    assert await codes("syrup") == ["1702"]
    assert await codes("cocoa bean") == ["1801"]
    names_of_codes = uk_company_lists._Commodities(
        {"CommoditySearchId": code, "Description": name}
        for code, name in publisher.commodities.items()
    )
    assert not any({"COCOA"} <= part for part in names_of_codes._first["1704"])
    with pytest.raises(InvalidOptions, match="No product could be read"):
        await ask(TRADERS, product="the")


def test_everyday_foods_have_their_own_codes() -> None:
    def codes(word: str) -> list[str]:
        known = uk_company_lists._known_word("products", word, exact=True)
        return known[0] if known else []

    assert codes("sugar") == ["1701", "1702"]
    assert codes("salt") == ["2501"]
    assert codes("butter") == ["0405"]
    assert not any("1704".startswith(code) for code in codes("cocoa"))


async def test_a_shared_heading_is_narrowed_to_the_product(ask, publisher) -> None:
    publisher.commodities |= {
        "0808": "Apples, pears and quinces, fresh",
        "080810": "Fresh apples",
        "08081010": "Fresh cider apples",
        "08081080": "Fresh apples (excl. cider apples)",
        "080830": "Fresh pears",
        "08083090": "Fresh pears",
        "1509": "Olive oil and its fractions",
        "15091000": "Virgin olive oil",
        "15099000": "Refined olive fractions",
    }
    publisher.trades += [(1, 8083090, 202610, 1), (3, 8081080, 202610, 1)]
    apples = await ask(TRADERS, product="apples")
    assert [code["code"] for code in apples.data["codes_used"]] == ["080810"]
    assert ids(apples) == [3]
    # A heading about one product stays whole.
    oil = await ask(TRADERS, product="olive oil")
    assert [code["code"] for code in oil.data["codes_used"]] == ["1509"]
    # Potatoes and potato are one word.
    assert uk_company_lists._stem("POTATOES") == uk_company_lists._stem("POTATO")


async def test_trade_filed_by_chapter_only_is_mentioned(ask) -> None:
    told = "HMRC files some trade by chapter only"
    assert told in (await ask(TRADERS, product="coffee")).data["note"]
    assert told in (await ask(TRADER, trader_id=1, product="coffee")).data["note"]
    assert told not in (await ask(TRADERS, commodity_code="09")).data["note"]
    assert told not in (await ask(TRADERS, name="example")).data["note"]


async def test_commodity_codes_can_be_dotted_or_long(ask, publisher) -> None:
    assert ids(await ask(TRADERS, commodity_code="0901.11.0000")) == [1, 3]
    result = await ask(TRADERS, commodity_code=["0901.11.0000", "0902"])
    assert ids(result) == [1, 6, 3]
    assert "other_codes_that_mention_it" not in result.data
    with pytest.raises(InvalidOptions, match="starts with 77"):
        await ask(TRADERS, commodity_code="77")


async def test_a_chapter_includes_trade_without_a_named_product(ask) -> None:
    data = (await ask(TRADERS, commodity_code="09", months=60)).data
    assert data["traders"][0]["imports"]["first_month"] == "2016-01"
    hidden = [p for p in data["traders"][0]["products"] if p["code"] == "09"]
    assert "HMRC does not say which product" in hidden[0]["name"]


async def test_trader_pages(ask, publisher) -> None:
    first = await ask(TRADERS, product="coffee", limit=3)
    assert (first.page.next_cursor, first.page.total) == ("3", 4)
    second = await ask(TRADERS, product="coffee", limit=3, offset=3)
    assert (ids(second), second.page.next_cursor) == ([5], None)
    past = await ask(TRADERS, product="coffee", offset=30)
    assert "offset is past the last of 4 firms" in past.data["note"]


async def test_long_answers_are_read_in_pages(ask, publisher, monkeypatch) -> None:
    whole = (await ask(TRADERS, product="coffee")).data["traders"]
    publisher.page_rows = 2
    monkeypatch.setattr(uk_company_lists, "_MAX_PAGES", 20)
    assert (await ask(TRADERS, product="coffee")).data["traders"] == whole
    assert [row["monthly_records_in_period"] for row in whole] == [4, 1, 1, 1]
    monkeypatch.setattr(uk_company_lists, "_MAX_PAGES", 1)
    partial = await ask(TRADERS, product="coffee")
    assert "The total and order are partial" in partial.data["note"]


async def test_many_codes_are_split_over_queries(ask, publisher, monkeypatch) -> None:
    monkeypatch.setattr(uk_company_lists, "_CODE_ROOM", 60)
    assert ids(await ask(TRADERS, commodity_code=["0901", "8712"])) == [1, 2, 3, 5]
    monkeypatch.setattr(uk_company_lists, "_MAX_CODE_BATCHES", 1)
    with pytest.raises(InvalidOptions, match="separate codes"):
        await ask(TRADERS, commodity_code=["0901", "8712"])


async def test_an_empty_trader_answer_says_why(ask) -> None:
    nobody = await ask(TRADERS, name="Zzyzx Example")
    assert "HMRC names no trader called Zzyzx Example" in nobody.data["note"]
    other = await ask(TRADERS, name="Sample Cola", product="helicopters")
    assert "It has 1 traders with this name" in other.data["note"]
    place = await ask(TRADERS, product="helicopters", place="Leeds")
    assert "no firm that fits product, place from 2025-11" in place.data["note"]
    assert "Raise months" in place.data["note"]
    with pytest.raises(InvalidOptions, match="another word"):
        await ask(TRADERS, name="Select")


async def test_products_of_one_firm(ask) -> None:
    result = await ask(TRADER, trader_id=1)
    data = result.data
    assert data["trader"]["imports"] == {
        "first_month": "2016-01",
        "last_month": "2026-10",
        "products": 2,
    }
    assert [(row["code"], row["imported"]) for row in data["products"]] == [
        ("09011100", {"first_month": "2016-01", "last_month": "2026-10", "months": 4}),
        ("09012100", None),
        ("09", {"first_month": "2024-01", "last_month": "2024-01", "months": 1}),
    ]
    assert data["products"][1]["exported"]["first_month"] == "2026-10"
    assert data["products_by_year"] == {
        "2026": {"imported": 1, "exported": 1},
        "2025": {"imported": 1, "exported": 0},
        "2024": {"imported": 1, "exported": 0},
        "2016": {"imported": 1, "exported": 0},
    }
    assert "January 2016" in data["note"]
    assert result.page.total == 3


async def test_products_of_one_firm_can_be_narrowed(ask) -> None:
    data = (await ask(TRADER, trader_id=1, product="coffee", include_months=True)).data
    assert data["products"][0]["imported"]["all_months"] == [
        "2016-01",
        "2025-11",
        "2026-09",
        "2026-10",
    ]
    assert data["total"] == 2
    only = (await ask(TRADER, name="Example Coffee Ltd", direction="export")).data
    assert [row["code"] for row in only["products"]] == ["09012100"]
    assert "imported" not in only["products"][0]
    assert "EXAMPLE COFFEE HOLDINGS PLC, G2 1AA (trader_id 5)" in only["note"]
    none = (await ask(TRADER, trader_id=1, product="helicopters")).data
    assert "shows no trade of this kind" in none["note"]
    second = await ask(TRADER, trader_id=1, limit=1, offset=1)
    assert (second.data["products"][0]["code"], second.page.next_cursor) == ("09012100", "2")


async def test_missing_and_doubtful_traders(ask) -> None:
    with pytest.raises(ResourceNotFound, match="ID 77"):
        await ask(TRADER, trader_id=77)
    with pytest.raises(ResourceNotFound, match="no trader called"):
        await ask(TRADER, name="Zzyzx Example")
    with pytest.raises(InvalidOptions, match=r"trader_id 1\).*trader_id 5"):
        await ask(TRADER, name="Example")


async def test_a_refusal_by_hmrc_names_both_causes(ask, publisher) -> None:
    publisher.reply["/Trade"] = httpx.Response(403, text="Your request has been rejected.")
    with pytest.raises(
        UpstreamRateLimited, match="refused this query, or its limit of 60"
    ) as caught:
        await ask(TRADERS, product="coffee")
    assert "try once more" in str(caught.value)
    assert caught.value.headers["Retry-After"] == "60"


async def test_an_outage_is_reported(ask, publisher) -> None:
    publisher.reply["/CommoditySearch"] = httpx.Response(500, text="An error has occurred.")
    with pytest.raises(UpstreamError):
        await ask(TRADERS, product="coffee")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (EMPLOYERS, {"limit": 101}),
        (EMPLOYERS, {"offset": 100_001}),
        (EMPLOYERS, {"min_median_gap": 101}),
        (EMPLOYERS, {"year": 2016}),
        (EMPLOYERS, {"size": "tiny"}),
        (EMPLOYERS, {"name": "--"}),
        (EMPLOYERS, {"unknown": 1}),
        (EMPLOYER, {}),
        (EMPLOYER, {"employer_id": 1, "name": "example"}),
        (TRADERS, {}),
        (TRADERS, {"direction": "import"}),
        (TRADERS, {"product": "tea", "commodity_code": "0902"}),
        (TRADERS, {"commodity_code": "090"}),
        (TRADERS, {"commodity_code": []}),
        (TRADERS, {"commodity_code": ["0901"] * 11}),
        (TRADERS, {"product": "tea", "limit": 41}),
        (TRADERS, {"product": "tea", "months": 241}),
        (TRADER, {}),
        (TRADER, {"trader_id": 1, "name": "example"}),
        (TRADER, {"trader_id": 1, "limit": 501}),
    ],
)
async def test_bad_options_are_refused(ask, publisher, capability, options) -> None:
    with pytest.raises(ValidationError):
        await ask(capability, **options)
    assert publisher.urls == []


def test_the_word_tables_are_sound() -> None:
    tables = uk_company_lists._tables()
    divisions = tables["divisions"]
    for table in ("industries", "products"):
        words = [word for entry in tables[table] for word in entry["words"]]
        assert len(words) == len(set(words))
        assert all(uk_company_lists._tokens(word) for word in words)
        assert all(re.fullmatch(r"\d{2,8}|1", c) for e in tables[table] for c in e["codes"])
    codes = {code[:2] for entry in tables["industries"] for code in entry["codes"]} - {"1"}
    assert codes <= set(divisions)


async def test_a_pay_gap_file_without_rows_is_an_error_once_its_year_is_closed(
    ask, publisher
) -> None:
    publisher.files[2025] = []
    for capability in (EMPLOYERS, EMPLOYER):
        with pytest.raises(UpstreamError, match="not evidence"):
            await ask(capability, name="Example Software")


async def test_the_open_year_can_have_no_reports_yet(ask, publisher) -> None:
    publisher.files[2026] = []
    assert (await ask(EMPLOYERS, year=2026)).data["employers"] == []


async def test_changed_labels_are_not_an_empty_answer(ask, publisher) -> None:
    for row in publisher.files[2025]:
        row |= {"EmployerSize": "Band C", "SubmittedAfterTheDeadline": "late"}
    with pytest.raises(UpstreamError, match="Band C"):
        await ask(EMPLOYERS, size="250_499")
    with pytest.raises(UpstreamError, match="who was late"):
        await ask(EMPLOYERS, submitted_late=True)


async def test_traders_missing_from_the_address_list_are_not_left_out_in_silence(
    ask, publisher, monkeypatch
) -> None:
    listed = publisher._trader

    def lost(*keys: int) -> None:
        monkeypatch.setattr(
            publisher,
            "_trader",
            lambda parts: [row for row in listed(parts) if row["TraderId"] not in keys],
        )

    whole = await ask(TRADERS, commodity_code="0901")
    lost(whole.data["traders"][0]["trader_id"])
    part = await ask(TRADERS, commodity_code="0901")
    assert len(part.data["traders"]) == len(whole.data["traders"]) - 1
    assert "could not be read" in part.data["note"]
    lost(*FIRMS)
    with pytest.raises(UpstreamError):
        await ask(TRADERS, commodity_code="0901")
