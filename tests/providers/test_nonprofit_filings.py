from __future__ import annotations

import asyncio
import re

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import nonprofit_filings
from pergamon.providers.nonprofit_filings import (
    _COLUMNS,
    HOST,
    _levels,
    _split_state,
    _strings,
    _unsnappy,
    build_adapters,
)

KEY = "Indices/990xmls/index_all_years_efiledata_xmls_created_on_2026-01-02.parquet"
OAK, ELM, PINE, FIR, BIRCH = (f"10000000{n}" for n in range(1, 6))
OAK_OLD, OAK_2012 = "202301009349300101", "201301009349300101"
OAK_FIRST, OAK_AMENDED = "202501009349300101", "202503009349300102"
OAK_PRIOR, OAK_T = "202401009349300101", "202502009349300109"
BIRCH_T, PINE_PRIOR = "202502009349300501", "202401009349100301"
ELM_NOW, PINE_NOW, FIR_NOW = "202501009349200201", "202501009349100301", "202501009349300401"


def row(ein, object_id, form, year, end, name, revenue="", state="", site="", status="", assets=""):
    given = (ein, object_id, form, str(year), end, status, name, revenue, assets, state, site)
    return dict(zip(_COLUMNS, given, strict=True))


# Each part is a list of pages. The first page of the second part is old and is skipped.
PARTS = [
    [[row(OAK, OAK_OLD, "990", 2022, "2022-12-31", "OAK STREET HOUSING", "100000", "TX")]],
    [
        [row(OAK, OAK_2012, "990", 2012, "2012-12-31", "OLDEST OAK NAME", "90000", "TX")],
        [
            row(OAK, OAK_PRIOR, "990", 2023, "2023-12-31", "GROVE HOMES INC", "110000", "TX"),
            row(OAK, OAK_FIRST, "990", 2024, "2024-12-31", "OAK ST. HOUSING INC", "120000", "TX"),
            row(
                *(
                    OAK,
                    OAK_AMENDED,
                    "990",
                    2024,
                    "2024-12-31",
                    "OAK ST. HOUSING INC",
                    "120000",
                    "TX",
                ),
                *("www.Oak.example.org", "Amended"),
            ),
            row(OAK, OAK_T, "990T", 2024, "2024-12-31", "OAK ST. HOUSING INC"),
            row(ELM, ELM_NOW, "990EZ", 2024, "2024-12-31", "ELM CHILDREN'S HOUSING", "50000"),
            row(PINE, PINE_PRIOR, "990PF", 2023, "2023-12-31", "PINE HOUSING", "99999000"),
            row(PINE, PINE_NOW, "990PF", 2024, "2024-12-31", "PINE HOUSING FOUNDATION", "70000"),
            row(FIR, FIR_NOW, "990", 2024, "2024-12-31", "Y.M.C.A. OF FIR HOUSING", "900000", "NM"),
            row(ELM, "202401009349200201", "990EZ", 2023, "2023-12-31", "ELM HOUSING", "99999000"),
            row(BIRCH, BIRCH_T, "990T", 2024, "2024-12-31", "BIRCH HOUSING TRUST"),
        ],
    ],
]


# A small Parquet writer


def varint(value):
    out = b""
    while value > 127:
        out += bytes([value & 127 | 128])
        value >>= 7
    return out + bytes([value])


def item(value):
    if isinstance(value, int):
        return 5, varint(value << 1)
    if isinstance(value, bytes):
        return 8, varint(len(value)) + value
    if isinstance(value, dict):
        return 12, struct(value)
    kind = item(value[0])[0]
    head = bytes([len(value) << 4 | kind]) if len(value) < 15 else bytes([240 | kind, len(value)])
    return 9, head + b"".join(item(v)[1] for v in value)


def struct(fields):
    out, last = b"", 0
    for number, value in sorted(fields.items()):
        kind, body = item(value)
        out += bytes([(number - last) << 4 | kind]) + body
        last = number
    return out + b"\0"


def plain(values):
    return b"".join(len(v).to_bytes(4, "little") + v for v in values)


def squeeze(data):
    out = varint(len(data))
    for at in range(0, len(data), 60):
        piece = data[at : at + 60]
        out += bytes([len(piece) - 1 << 2]) + piece
    return out


def column(pages, name, packed):
    """One column. Packed columns use a dictionary and Snappy, others are plain."""
    seal = squeeze if packed else bytes
    words = sorted({r[name].encode() for page in pages for r in page if r[name]})
    out = b""
    if packed:
        body = seal(plain(words))
        out += struct({1: 2, 2: 0, 3: len(body), 7: {1: len(words), 2: 0}}) + body
    for page in pages:
        given = [r[name].encode() for r in page]
        bits = b"".join(varint(2) + bytes([bool(v)]) for v in given)
        body = len(bits).to_bytes(4, "little") + bits
        there = [v for v in given if v]
        if packed:
            body += b"\x08" + b"".join(varint(2) + bytes([words.index(v)]) for v in there)
        else:
            body += plain(there)
        body = seal(body)
        stats = {5: max(there, default=b""), 6: min(there, default=b"")}
        header = {1: len(page), 2: 8 if packed else 0, 3: 3, 4: 3, 5: stats}
        out += struct({1: 0, 2: 0, 3: len(body), 5: header}) + body
    return out


def parquet(parts, columns=_COLUMNS):
    out, groups = b"PAR1", []
    for pages in parts:
        metas = []
        for name in columns:
            packed = name in ("TaxYear", "FormType", "OrganizationName")
            data = column(pages, name, packed)
            years = [r[name].encode() for page in pages for r in page] or [b""]
            metas.append(
                {
                    3: {
                        1: 6,
                        3: [name.encode()],
                        4: int(packed),
                        7: len(data),
                        9: len(out),
                        12: {5: max(years), 6: min(years)},
                    }
                }
            )
            out += data
        groups.append({1: metas, 3: sum(map(len, pages))})
    footer = struct({4: groups})
    return out + footer + len(footer).to_bytes(4, "little") + b"PAR1"


# Returns, in the shape the IRS uses


def block(name, *children, **values):
    inner = "".join(children) + "".join(f"<{k}>{v}</{k}>" for k, v in values.items())
    return f"<{name}>{inner}</{name}>"


def address(street, city, state, zip_code):
    return block(
        "USAddress",
        AddressLine1Txt=street,
        CityNm=city,
        StateAbbreviationCd=state,
        ZIPCd=zip_code,
    )


def filed(ein, name, form, year, body, state="TX", extra="", end=None):
    header = block(
        "ReturnHeader",
        block(
            "Filer",
            block("BusinessName", BusinessNameLine1Txt=name),
            address("1 Main St", "Austin", state, "78701"),
            EIN=ein,
            PhoneNum="5125550100",
        ),
        block(
            "BusinessOfficerGrp",
            PersonNm="Ada Example",
            PersonTitleTxt="CEO",
            SignatureDt=f"{year + 1}-05-01",
        ),
        block(
            "PreparerFirmGrp",
            block("PreparerFirmName", BusinessNameLine1Txt="Sample Tax LLP"),
            PreparerFirmEIN="999999999",
        ),
        ReturnTs=f"{year + 1}-05-02T10:00:00-05:00",
        TaxPeriodBeginDt=f"{year}-01-01",
        TaxPeriodEndDt=end or f"{year}-12-31",
        ReturnTypeCd=form,
        TaxYr=year,
    )
    data = block("ReturnData", *([block(f"IRS{form}", body)] if body else []), extra)
    return f'<Return xmlns="http://www.irs.gov/efile">{header}{data}</Return>'


def worker(name, title, pay, *boxes, related=0, other=0):
    return block(
        "Form990PartVIISectionAGrp",
        PersonNm=name,
        TitleTxt=title,
        AverageHoursPerWeekRt="40.00",
        **dict.fromkeys(boxes, "X"),
        ReportableCompFromOrgAmt=pay,
        ReportableCompFromRltdOrgAmt=related,
        OtherCompensationAmt=other,
    )


def vendor(name, service, amount, person=False):
    firm = block("BusinessName", BusinessNameLine1Txt=name)
    who = block("ContractorName", block("PersonNm", name) if person else firm)
    place = block("ContractorAddress", address("9 Vendor Way", "Waco", "TX", "76701"))
    return block(
        "ContractorCompensationGrp", who, place, ServicesDesc=service, CompensationAmt=amount
    )


FULL = "".join(
    (
        worker("Cam Former", "Past CFO", 90, "OfficerInd", "FormerOfcrDirectorTrusteeInd"),
        worker("Bea Board", "Director", 0, "IndividualTrusteeOrDirectorInd"),
        worker("Ada Example", "CEO", 200000, "OfficerInd", related=5000, other=1000),
        worker("Dee Staff", "Head of IT", 300000, "HighestCompensatedEmployeeInd"),
        vendor("NONE", "", 0),
        vendor("Small Build LLC", "Repairs", 110000, person=True),
        vendor("Big Build LLC", "Construction", 450000),
        vendor("Pat Sample", "Consulting", 120000, person=True),
        block("InformationTechnologyGrp", TotalAmt=7000),
        block("BooksInCareOfDetail", address("5 Home Ln", "Austin", "TX", "78702"), PersonNm="Lee"),
    )
) + "".join(
    f"<{k}>{v}</{k}>"
    for k, v in {
        "AmendedReturnInd": "X",
        "PrincipalOfficerNm": "Ada Example",
        "WebsiteAddressTxt": "www.oak.example.org",
        "Organization501c3Ind": "X",
        "CYTotalRevenueAmt": 120,
        "CYTotalExpensesAmt": 0,
        "TotalAssetsEOYAmt": 900,
        "TotalEmployeeCnt": 12,
        "MissionDesc": "Homes for\n all",
        "CntrctRcvdGreaterThan100KCnt": 3,
        "Desc": "Building homes",
        "ExpenseAmt": 80,
    }.items()
)
PAY = block(
    "IRS990ScheduleJ",
    block(
        "RltdOrgOfficerTrstKeyEmplGrp",
        PersonNm="ADA EXAMPLE",
        BaseCompensationFilingOrgAmt=150000,
        BonusFilingOrganizationAmount=50000,
    ),
)
PLAIN = "<CYTotalRevenueAmt>120</CYTotalRevenueAmt><WebsiteAddressTxt>N/A</WebsiteAddressTxt>"
RETURNS = {
    OAK_AMENDED: filed(OAK, "OAK ST. HOUSING INC", "990", 2024, FULL, extra=PAY),
    OAK_FIRST: filed(OAK, "OAK ST. HOUSING INC", "990", 2024, PLAIN),
    OAK_PRIOR: filed(OAK, "GROVE HOMES INC", "990", 2023, PLAIN),
    OAK_OLD: filed(OAK, "OAK STREET HOUSING", "990", 2022, PLAIN),
    PINE_PRIOR: filed(PINE, "PINE HOUSING", "990PF", 2023, "<FMVAssetsEOYAmt>5</FMVAssetsEOYAmt>"),
    BIRCH_T: filed(BIRCH, "BIRCH HOUSING TRUST", "990T", 2024, ""),
    OAK_T: filed(OAK, "OAK ST. HOUSING INC", "990T", 2024, ""),
    ELM_NOW: filed(
        ELM,
        "ELM CHILDREN'S HOUSING",
        "990EZ",
        2024,
        block(
            "OfficerDirectorTrusteeEmplGrp",
            PersonNm="Eve Sample",
            TitleTxt="Treasurer",
            CompensationAmt=4000,
        )
        + block("Form990TotalAssetsGrp", EOYAmt=33)
        + "<TotalRevenueAmt>50</TotalRevenueAmt>",
    ),
    PINE_NOW: filed(
        PINE,
        "PINE HOUSING FOUNDATION",
        "990PF",
        2024,
        block(
            "OfficerDirTrstKeyEmplInfoGrp",
            block(
                "OfficerDirTrstKeyEmplGrp",
                address("7 Home Rd", "Santa Fe", "NM", "87501"),
                PersonNm="Pia Sample",
                TitleTxt="Trustee",
                CompensationAmt=10,
                EmployeeBenefitProgramAmt=2,
            ),
            block(
                "OfficerDirTrstKeyEmplGrp",
                block("BusinessName", BusinessNameLine1Txt="Sample Trust Bank"),
                address("8 Bank Rd", "Santa Fe", "NM", "87501"),
                TitleTxt="Trustee",
            ),
            ContractorPaidOver50kCnt=0,
        )
        + block("AnalysisOfRevenueAndExpenses", TotalRevAndExpnssAmt=70),
        state="NM",
    ),
    FIR_NOW: filed(FIR, "Y.M.C.A. OF FIR HOUSING", "990", 2024, PLAIN, state="NM"),
    OAK_2012: (
        '<Return xmlns="http://www.irs.gov/efile"><ReturnHeader>'
        "<Timestamp>2013-05-01T10:00:00-05:00</Timestamp><TaxPeriodEndDate>2012-12-31"
        "</TaxPeriodEndDate><ReturnType>990</ReturnType><TaxYear>2012</TaxYear><Filer>"
        f"<EIN>{OAK}</EIN><Name><BusinessNameLine1>OLDEST OAK NAME</BusinessNameLine1></Name>"
        "<Phone>5125550199</Phone></Filer></ReturnHeader><ReturnData><IRS990>"
        "<TotalRevenueCurrentYear>90</TotalRevenueCurrentYear>"
        "<Form990PartVIISectionA><NamePerson>Old Sample</NamePerson><Title>CHAIR</Title>"
        "<Officer>X</Officer><ReportableCompFromOrganization>7</ReportableCompFromOrganization>"
        "</Form990PartVIISectionA>"
        "<ContractorCompensation><NameOfContractor><NameBusiness><BusinessNameLine1>OLD VENDOR"
        "</BusinessNameLine1></NameBusiness></NameOfContractor><DescriptionOfServices>IT"
        "</DescriptionOfServices><Compensation>8</Compensation></ContractorCompensation>"
        "</IRS990></ReturnData></Return>"
    ),
}


class Bucket:
    def __init__(self, index=None):
        self.index = parquet(PARTS) if index is None else index
        self.returns = dict(RETURNS)
        self.etag, self.truncated = '"one"', "false"
        self.key, self.old_key = KEY, KEY.replace("2026", "2025")
        self.short = 0
        self.asked: list[httpx.Request] = []
        self.failing = ""

    def __call__(self, request):
        self.asked.append(request)
        path = request.url.path.lstrip("/")
        assert request.url.host == HOST
        if self.failing and self.failing in str(request.url):
            return httpx.Response(500)
        if not path:
            keys = (self.key, self.old_key, KEY.replace("parquet", "csv"))
            listed = "".join(block("Contents", Key=k, Size=len(self.index)) for k in keys if k)
            return httpx.Response(
                200, text=block("ListBucketResult", listed, IsTruncated=self.truncated)
            )
        wanted = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("range", ""))
        if path == self.key:
            data = self.index
        else:
            found = re.fullmatch(r"EfileData/XmlFiles/(\d{18})_public\.xml", path)
            if not found or found[1] not in self.returns:
                return httpx.Response(404)
            data = self.returns[found[1]].encode()
        if not wanted:
            return httpx.Response(200, content=data, headers={"etag": self.etag})
        first, last = int(wanted[1]), min(int(wanted[2]), len(data) - 1)
        piece = data[first : last + 1]
        if path == self.key and self.short:
            piece = piece[: -self.short]
        spread = f"bytes {first}-{last}/{len(data)}"
        return httpx.Response(
            206, content=piece, headers={"etag": self.etag, "content-range": spread}
        )


@pytest.fixture
def bucket():
    return Bucket()


@pytest.fixture
def ask(settings: Settings, bucket):
    http = HttpGateway(settings, transport=httpx.MockTransport(bucket), resolve_dns=False)
    adapter = build_adapters(settings, http)[0]

    async def go(capability, **options):
        result = await call_adapter(adapter, capability, options)
        key = capability.partition(".")[0]
        assert result.data["count"] == len(result.data[key]) == len(result.primitives)
        assert result.data["total"] == result.page.total
        assert len({p.id for p in result.primitives}) == len(result.primitives)
        return result

    return go


def names(result, key="filings"):
    return [each["name"] for each in result.data[key]]


async def test_officer_row_and_order(ask, bucket):
    result = await ask("officers.list", ein="10-0000001")
    # Officers first, then best paid staff, directors and former staff.
    assert names(result, "officers") == ["Ada Example", "Dee Staff", "Bea Board", "Cam Former"]
    first = result.data["officers"][0]
    assert first["id"] == f"{OAK_AMENDED}:person:3"
    assert (first["title"], first["roles"], first["status"]) == ("CEO", ["officer"], "current")
    assert first["pay_from_organization"] == 200000
    assert first["pay_from_related_organizations"] == 5000
    assert (first["other_pay_and_benefits"], first["total_pay"]) == (1000, 206000)
    assert first["pay_detail"]["bonus"] == 50000 and first["pay_detail"]["deferred_pay"] is None
    assert first["return_url"] == f"https://{HOST}/EfileData/XmlFiles/{OAK_AMENDED}_public.xml"
    assert result.data["officers"][1]["pay_detail"] is None
    assert result.data["officers"][3]["status"] == "former"
    filing = result.data["filing"]
    assert filing["principal_officer"] == filing["signed_by"]["name"] == "Ada Example"
    assert (filing["period_end"], filing["index_date"]) == ("2024-12-31", "2026-01-02")
    person = result.primitives[0]
    assert (person.name, person.affiliations) == ("Ada Example", ["OAK ST. HOUSING INC"])
    assert person.identifiers == {"organization_ein": OAK, "object_id": OAK_AMENDED}
    listing = bucket.asked[0].url.params
    assert listing["prefix"].startswith("Indices/990xmls/index_all_years")
    ranges = [r.headers.get("range") for r in bucket.asked if r.url.path.endswith("parquet")]
    assert ranges and all(ranges)


async def test_amended_return_is_used_and_named(ask):
    filing = (await ask("officers.list", ein=OAK)).data["filing"]
    assert (filing["object_id"], filing["amended"]) == (OAK_AMENDED, True)
    assert "2 returns cover this period. The last one received is used." in filing["return_used"]
    assert [r["object_id"] for r in filing["other_returns_for_period"]] == [OAK_FIRST]


async def test_older_years_and_older_schema(ask):
    result = await ask("officers.list", ein=OAK, tax_year=2012)
    person = result.data["officers"][0]
    assert (person["name"], person["title"], person["total_pay"]) == ("Old Sample", "CHAIR", 7)
    assert "tax year 2012" in result.data["filing"]["return_used"]
    vendors = await ask("contractors.list", ein=OAK, tax_year=2012)
    assert (vendors.data["contractors"][0]["name"], vendors.data["contractors"][0]["amount"]) == (
        "OLD VENDOR",
        8,
    )
    organization = (await ask("organizations.get", object_id=OAK_2012)).data["organizations"][0]
    assert (organization["revenue"], organization["phone"]) == (90, "5125550199")


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"role": "officer"}, ["Ada Example", "Cam Former"]),
        ({"role": "former"}, ["Cam Former"]),
        ({"min_pay": 206000, "sort": "pay"}, ["Dee Staff", "Ada Example"]),
        ({"min_pay": 206001}, ["Dee Staff"]),
        ({"query": "head it"}, ["Dee Staff"]),
        ({"sort": "as_filed"}, ["Cam Former", "Bea Board", "Ada Example", "Dee Staff"]),
    ],
)
async def test_officer_filters(ask, options, expected):
    assert names(await ask("officers.list", ein=OAK, **options), "officers") == expected


async def test_officer_paging(ask):
    seen, cursor = [], "0"
    while cursor:
        page = await ask("officers.list", ein=OAK, limit=3, offset=int(cursor))
        seen += names(page, "officers")
        cursor = page.page.next_cursor
    assert len(seen) == len(set(seen)) == 4
    exact = await ask("officers.list", ein=OAK, limit=2, offset=2)
    assert exact.page.next_cursor is None and exact.data["total"] == 4
    past = await ask("officers.list", ein=OAK, offset=9)
    assert past.data["officers"] == [] and "past the last one" in past.data["note"]
    assert past.page.next_cursor is None


async def test_short_and_foundation_forms(ask):
    short = (await ask("officers.list", ein=ELM, role="officer")).data["officers"][0]
    assert (short["name"], short["pay_from_organization"], short["status"]) == (
        "Eve Sample",
        4000,
        None,
    )
    result = await ask("officers.list", ein=PINE)
    person, bank = result.data["officers"]
    assert person["total_pay"] == 12 and person["address"]["street"] == "7 Home Rd"
    assert person["address_note"] == "This may be a home address."
    assert bank["is_person"] is False and bank["address_note"] is None
    assert bank["total_pay"] is None
    assert [p.kind for p in result.primitives] == ["person", "organization"]


async def test_contractors(ask):
    result = await ask("contractors.list", ein=OAK)
    rows = result.data["contractors"]
    assert names(result, "contractors") == ["Big Build LLC", "Pat Sample", "Small Build LLC"]
    assert (rows[0]["service"], rows[0]["amount"]) == ("Construction", 450000)
    assert rows[0]["address"]["city"] == "Waco" and rows[0]["address_note"] is None
    assert rows[1]["address_note"] == "This may be a home address."
    # A firm typed into the field for people is still a firm.
    assert rows[2]["is_person"] is False and rows[2]["address_note"] is None
    assert result.data["filing"]["contractors_paid_over_threshold"] == 3
    assert "five highest paid" in result.data["note"] and "$100,000" in result.data["note"]
    assert names(await ask("contractors.list", ein=OAK, query="repairs"), "contractors") == [
        "Small Build LLC"
    ]
    page = await ask("contractors.list", ein=OAK, limit=1, offset=1)
    assert names(page, "contractors") == ["Pat Sample"] and page.page.next_cursor == "2"
    none = await ask("contractors.list", ein=PINE)
    assert none.data["total"] == 0 and "$50,000" in none.data["note"]


async def test_organization(ask):
    result = await ask("organizations.get", ein=OAK)
    row = result.data["organizations"][0]
    assert (row["phone"], row["website"], row["employees"]) == (
        "5125550100",
        "www.oak.example.org",
        12,
    )
    assert (row["revenue"], row["expenses"], row["assets"]) == (120, 0, 900)
    assert row["mission"] == "Homes for all" and row["tax_status"] == "501(c)(3)"
    assert row["spending"]["information_technology"] == 7000 and row["spending"]["legal"] is None
    assert row["programs"][0] == {
        "description": "Building homes",
        "expenses": 80,
        "grants": None,
        "revenue": None,
    }
    assert row["return_preparer"]["firm"] == "Sample Tax LLP"
    assert row["books_kept_by"]["address_note"] == "This may be a home address."
    assert result.primitives[0].headquarters == "1 Main St, Austin, TX 78701"
    short = (await ask("organizations.get", ein=ELM)).data
    assert short["organizations"][0]["assets"] == 33
    assert short["organizations"][0]["employees"] is None and "short form" in short["note"]


async def test_search_by_ein(ask):
    result = await ask("filings.search", ein=OAK)
    assert [f["object_id"] for f in result.data["filings"]] == [
        OAK_AMENDED,
        OAK_FIRST,
        OAK_T,
        OAK_PRIOR,
    ]
    assert "tax years 2023 on" in result.data["note"]
    assert result.primitives[0].entity_name == "OAK ST. HOUSING INC"
    everything = await ask("filings.search", ein=OAK, all_years=True, limit=4, offset=4)
    assert [f["object_id"] for f in everything.data["filings"]] == [OAK_OLD, OAK_2012]
    assert everything.data["total"] == 6 and everything.page.next_cursor is None
    one = await ask("filings.search", ein=OAK, form_type="990T")
    assert [f["object_id"] for f in one.data["filings"]] == [OAK_T]
    year = await ask("filings.search", ein=OAK, tax_year=2022)
    assert [f["object_id"] for f in year.data["filings"]] == [OAK_OLD]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Oak Street Housing", []),
        ("oak st housing", [OAK]),
        ("The Oak St. Housing, Incorporated", [OAK]),
        ("elm childrens housing", [ELM]),
        ("Elm Children\u2019s Housing", [ELM]),
        ("\u00c9lm children housing", [ELM]),
        ("YMCA fir", [FIR]),
        ("Young Men's Christian Association of Fir", [FIR]),
        ("Pine Housing Fdn", [PINE]),
        ("https://www.oak.example.org/about?x=1", [OAK]),
        ("example.org", []),
        ("10-0000001", [OAK] * 4),
        ("EIN 100000003", [PINE] * 2),
        (f"https://example.org/organizations/{PINE}", [PINE] * 2),
        ("the inc", []),
        ("zebra", []),
    ],
)
async def test_names_people_type(ask, query, expected):
    result = await ask("filings.search", name=query)
    assert [f["ein"] for f in result.data["filings"]] == expected
    assert result.data["note"]


async def test_name_order_paging_and_form(ask):
    result = await ask("filings.search", name="housing", limit=3)
    # The largest revenue comes first when names are equally close.
    assert [f["ein"] for f in result.data["filings"]] == [FIR, OAK, PINE]
    assert (result.data["total"], result.page.next_cursor) == (4, "3")
    last = await ask("filings.search", name="housing", limit=3, offset=3)
    assert [f["ein"] for f in last.data["filings"]] == [ELM] and last.page.next_cursor is None
    past = await ask("filings.search", name="housing", offset=4)
    assert past.data["filings"] == [] and "past the last one" in past.data["note"]
    only = await ask("filings.search", name="housing", form_type="990PF")
    assert [f["ein"] for f in only.data["filings"]] == [PINE]
    exact = await ask("filings.search", name="pine housing foundation")
    assert exact.data["filings"][0]["match"] == "same name"
    begins = await ask("filings.search", name="oak st")
    assert begins.data["filings"][0]["match"] == "name begins with these words"
    inside = await ask("filings.search", name="fir")
    assert inside.data["filings"][0]["match"] == "name contains these words"
    business = await ask("filings.search", name="birch housing", form_type="990T")
    assert names(business) == ["BIRCH HOUSING TRUST"]
    assert names(await ask("filings.search", name="birch housing")) == []


async def test_earlier_name_says_so(ask):
    found = (await ask("filings.search", name="grove homes")).data["filings"][0]
    assert found["name"] == "OAK ST. HOUSING INC" and found["matched_name"] == "GROVE HOMES INC"
    closer = (await ask("filings.search", name="elm housing")).data["filings"][0]
    assert (closer["match"], closer["matched_name"]) == ("same name", "ELM HOUSING")
    assert closer["tax_year"] == 2024
    other = (await ask("filings.search", name="pine housing")).data["filings"][0]
    assert (other["match"], other["matched_name"]) == ("same name", "PINE HOUSING")


async def test_state(ask, monkeypatch):
    result = await ask("filings.search", name="housing", state="nm")
    assert [f["ein"] for f in result.data["filings"]] == [FIR, PINE]
    assert result.data["matches_not_checked"] == 0
    typed = await ask("filings.search", name="housing, TX")
    assert typed.data["searched_as"] == {"name": "housing", "state": "TX"}
    assert [f["ein"] for f in typed.data["filings"]] == [OAK, ELM]
    spelled = await ask("filings.search", name="housing in new mexico")
    assert [f["ein"] for f in spelled.data["filings"]] == [FIR, PINE]
    nowhere = await ask("filings.search", name="housing", state="ME")
    assert nowhere.data["total"] == 0 and "in ME" in nowhere.data["note"]
    monkeypatch.setattr(nonprofit_filings, "_ADDRESS_CHECKS", 1)
    partial = await ask("filings.search", name="housing", state="NM")
    assert partial.data["matches_not_checked"] == 2
    assert "This list is not complete. 2 more" in partial.data["note"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Rotary Club, WV", ("Rotary Club", "WV", True)),
        ("Rotary Club West Virginia", ("Rotary Club", "WV", False)),
        ("Goodwill (TX)", ("Goodwill", "TX", True)),
        ("Sons of Italy in PA", ("Sons of Italy", "PA", True)),
        ("friends of la", ("friends of", "LA", False)),
        ("Texas", None),
        ("Feeding America", None),
    ],
)
def test_state_at_the_end_of_a_name(name, expected):
    assert _split_state(name) == expected


@pytest.mark.parametrize(
    "capability",
    [
        *("officers.list", "contractors.list", "grants.list", "affiliates.list"),
        *("facilities.list", "organizations.get"),
    ],
)
async def test_no_match_is_empty_with_a_reason(ask, capability):
    missing = await ask(capability, ein="999999999")
    assert missing.data["total"] == 0 and "paper filers" in missing.data["note"]
    year = await ask(capability, ein=ELM, tax_year=2022)
    assert year.data["total"] == 0 and "tax year 2022" in year.data["note"]
    unknown = await ask(capability, object_id="202401009349399999")
    assert unknown.data["total"] == 0 and "There is no return" in unknown.data["note"]
    business = await ask(capability, object_id=OAK_T)
    assert business.data["total"] == 0 and "990-T" in business.data["note"]


async def test_filters_that_match_nobody(ask):
    people = await ask("officers.list", ein=OAK, query="zebra")
    assert people.data["note"] == "None of the 4 people on this return match these filters."
    vendors = await ask("contractors.list", ein=OAK, query="zebra")
    assert vendors.data["note"] == "None of the 3 vendors on this return match the query."
    assert (await ask("filings.search", ein="999999999")).data["total"] == 0


async def test_link_as_object_id(ask, bucket):
    url = f"https://{HOST}/EfileData/XmlFiles/{OAK_AMENDED}_public.xml"
    assert (await ask("officers.list", object_id=url)).data["total"] == 4
    assert not any(r.url.path.endswith("parquet") for r in bucket.asked)


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("filings.search", {}),
        ("filings.search", {"ein": OAK, "name": "oak"}),
        ("filings.search", {"ein": OAK, "state": "TX"}),
        ("filings.search", {"ein": OAK, "all_years": True, "tax_year": 2024}),
        ("filings.search", {"name": "--"}),
        ("filings.search", {"name": "oak", "limit": 26}),
        ("filings.search", {"name": "oak", "state": "Texas"}),
        ("filings.search", {"name": "oak", "url": "https://example.org"}),
        ("officers.list", {}),
        ("officers.list", {"ein": "12345"}),
        ("officers.list", {"ein": OAK, "object_id": OAK_T}),
        ("officers.list", {"object_id": OAK_T, "tax_year": 2024}),
        ("officers.list", {"ein": OAK, "role": "boss"}),
        ("officers.list", {"ein": OAK, "offset": -1}),
        ("contractors.list", {"ein": OAK, "limit": 201}),
        ("organizations.get", {"ein": OAK, "tax_year": 1999}),
    ],
)
async def test_invalid_options(ask, bucket, capability, options):
    with pytest.raises(ValidationError):
        await ask(capability, **options)
    assert bucket.asked == []


@pytest.mark.parametrize("failing", ["list-type", "parquet", OAK_AMENDED])
async def test_upstream_failure(ask, bucket, failing):
    bucket.failing = failing
    with pytest.raises(UpstreamError):
        await ask("officers.list", ein=OAK)


@pytest.mark.parametrize("name", _COLUMNS)
async def test_missing_index_column(ask, bucket, name):
    bucket.index = parquet(PARTS, [c for c in _COLUMNS if c != name])
    with pytest.raises(UpstreamError, match=name):
        await ask("filings.search", ein=OAK)


async def test_cut_off_index(ask, bucket):
    bucket.short = 1
    with pytest.raises(UpstreamError, match="cut-off"):
        await ask("filings.search", ein=OAK)


async def test_index_with_lost_rows(ask, bucket):
    # The footer promises more rows than the pages hold.
    whole = parquet(PARTS)
    at = whole.rindex(struct({3: 11})[:2][1:] + b"\0")
    bucket.index = whole[:at] + varint(12 << 1) + whole[at + 1 :]
    with pytest.raises(UpstreamError, match="has 11 rows, not 12"):
        await ask("filings.search", ein=OAK)


async def test_replaced_index(ask, bucket):
    await ask("officers.list", ein=OAK)
    bucket.etag = '"two"'
    with pytest.raises(UpstreamError, match="replaced its index"):
        await ask("filings.search", name="housing")
    # The next call starts again from the new file.
    assert (await ask("filings.search", name="housing")).data["total"] == 4


async def test_file_list_problems(ask, bucket):
    bucket.truncated = "true"
    with pytest.raises(UpstreamError, match="only part of its file list"):
        await ask("filings.search", ein=OAK)
    bucket.truncated, bucket.key = "false", ""
    bucket.old_key = ""
    with pytest.raises(UpstreamError, match="no longer lists a Parquet index"):
        await ask("filings.search", ein=OAK)


async def test_not_parquet(ask, bucket):
    bucket.index = b"<html>" * 50
    with pytest.raises(UpstreamError, match="not a Parquet file"):
        await ask("filings.search", ein=OAK)


async def test_broken_returns(ask, bucket):
    whole = bucket.returns[OAK_AMENDED]
    bucket.returns[OAK_AMENDED] = whole[: len(whole) // 2]
    with pytest.raises(UpstreamError, match="cut off or not XML"):
        await ask("officers.list", ein=OAK)
    bucket.returns[OAK_AMENDED] = whole.replace("IRS990>", "IRS1040>")
    with pytest.raises(UpstreamError, match="no Form 990 section"):
        await ask("officers.list", ein=OAK)
    bucket.returns[OAK_AMENDED] = '<!DOCTYPE r [<!ENTITY a "b">]>' + whole
    with pytest.raises(UpstreamError, match="cut off or not XML"):
        await ask("officers.list", ein=OAK)
    del bucket.returns[OAK_AMENDED]
    with pytest.raises(UpstreamError, match="lists return"):
        await ask("officers.list", ein=OAK)


async def test_answers_are_kept_but_not_changed(ask):
    before = (await ask("officers.list", ein=OAK, sort="pay")).data["officers"]
    after = (await ask("officers.list", ein=OAK, sort="pay")).data["officers"]
    assert before == after


def test_snappy_and_levels():
    # "abcd", a copy of 8 bytes from 4 back, then a two-byte offset copy.
    assert _unsnappy(bytes([15, 3 << 2]) + b"abcd" + bytes([1 | 4 << 2, 4, 2 | 2 << 2, 4, 0])) == (
        b"abcdabcdabcdabc"
    )
    long = b"x" * 300
    assert _unsnappy(varint(300) + bytes([61 << 2]) + (299).to_bytes(2, "little") + long) == long
    with pytest.raises(ValueError, match="cut off"):
        _unsnappy(bytes([9, 3 << 2]) + b"abcd")
    # One group of eight 3-bit numbers, then a run of five.
    packed = sum(n << 3 * n for n in range(8)).to_bytes(3, "little")
    assert _levels(b"\x03" + packed + b"\x0a\x06", 3, 13) == [*range(8), 6, 6, 6, 6, 6]
    # Single bits, the lowest first.
    assert _levels(b"\x05\x05\x80", 1, 16) == [1, 0, 1, *[0] * 12, 1]


@pytest.mark.parametrize("values", [[b"a", b"bcd"], [b"x" * 300, b"y"], [b"", b"y"], []])
def test_strings(values):
    assert _strings(plain(values), len(values)) == values


def test_descriptor(settings):
    adapter = build_adapters(settings, HttpGateway(settings, resolve_dns=False))[0]
    about = adapter.describe()
    assert {c.id for c in about.capabilities} == adapter.primitive_capabilities()
    assert "No separate license" in about.license


# Names of well known organizations


def index_of(*rows, older=()):
    """An index with these recent rows and these rows from before tax year 2023."""
    older = list(older) or [row(ELM, OAK_OLD, "990", 2022, "2022-12-31", "OLD")]
    return parquet([[older], [rows or [row(ELM, ELM_NOW, "990EZ", 2024, "2024-12-31", "NEW")]]])


def small(bucket, *found, year=2024, form="990", state=""):
    """Index some organizations as (name, revenue), with a short return for each."""
    rows = []
    for n, (name, revenue) in enumerate(found, 1):
        ein, object_id = f"20000000{n}", f"{year + 1}010093493{n:05}"
        rows.append(row(ein, object_id, form, year, f"{year}-12-31", name, str(revenue), state))
        bucket.returns[object_id] = filed(ein, name, form, year, PLAIN, state="NM")
    return rows


@pytest.mark.parametrize(
    ("query", "indexed", "first"),
    [
        # A tiny namesake does not hide the national organization.
        ("oak cross", [("OAK CROSS", 9000), ("AMERICAN NATIONAL OAK CROSS", 3_000_000_000)], 1),
        ("oak cross", [("OAK CROSS OF ELM", 90_000), ("NATIONAL OAK CROSS", 3_000_000_000)], 1),
        # The same name wins when the sizes are near.
        ("oak cross", [("AMERICAN NATIONAL OAK CROSS", 50_000_000), ("OAK CROSS INC", 9e6)], 1),
        ("oak for elm", [("ELM FOR OAK", 90_000_000), ("THE OAK FOR ELM FUND", 900_000)], 1),
        # A small word still counts.
        ("partners in oak", [("PARTNERS FOR OAK", 20_000_000), ("PARTNERS IN OAK", 9e6)], 1),
        # The index drops commas and dots, which glues the end of some names.
        ("elm society", [("ELM SOCIETY HOMES", 90_000), ("ELM SOCIETYINC", 90_000)], 1),
        ("oakhelpers", [("OAKHELPERSORG", 90_000)], 0),
        ("oakhelpers org", [("OAKHELPERSORG", 90_000)], 0),
        ("peta", [("PEOPLE FOR THE ETHICAL TREATMENT OF ANIMALS INC", 90_000)], 0),
        ("ncaa", [("NATIONAL COLLEGIATE ATHLETIC ASSOCIATION", 90_000)], 0),
        ("national ms society", [("NATIONAL MULTIPLE SCLEROSIS SOCIETY", 90_000)], 0),
    ],
)
async def test_the_well_known_one_comes_first(ask, bucket, query, indexed, first):
    bucket.index = index_of(*small(bucket, *indexed))
    assert names(await ask("filings.search", name=query))[0] == indexed[first][0]


async def test_unknown_initials(ask):
    assert "spell them out" in (await ask("filings.search", name="qxz")).data["note"]


async def test_x1_a_page_on_another_site_is_no_website_of_a_nonprofit(ask, bucket):
    page = "www.facebook.com/oakexample"
    bucket.returns = {k: v.replace("www.oak.example.org", page) for k, v in bucket.returns.items()}
    result = await ask("organizations.get", ein=OAK)
    row = result.data["organizations"][0]
    assert (row["website"], row["web_page"], row["website_text"]) == (None, page, None)
    organization = next(item for item in result.primitives if item.kind == "organization")
    assert (organization.website, organization.attributes["web_page"]) == (None, page)


async def test_website_from_an_older_return(ask, bucket):
    old = row(FIR, OAK_OLD, "990", 2021, "2021-12-31", "FIR", site="http://WWW.Fir.example.org/a")
    bucket.index = index_of(row(FIR, FIR_NOW, "990", 2024, "2024-12-31", "FIR"), older=[old])
    found = (await ask("filings.search", name="fir.example.org")).data["filings"]
    assert [(f["object_id"], f["match"], f["matched_tax_year"]) for f in found] == [
        (FIR_NOW, "same website", 2021)
    ]
    # Part of a domain and a subdomain are other sites.
    assert names(await ask("filings.search", name="r.example.org")) == []
    assert names(await ask("filings.search", name="example.org")) == []


async def test_state_reads_the_closest_names_first(ask, bucket, monkeypatch):
    monkeypatch.setattr(nonprofit_filings, "_ADDRESS_CHECKS", 1)
    others = [
        ("SMALL OAK FOUNDATION", 0),
        ("OAK FOUNDATION", 900_000_000),
        ("TINY OAK FOUNDATION", 5),
    ]
    bucket.index = index_of(*small(bucket, *others, form="990PF"))
    bucket.returns = {k: v.replace("990<", "990PF<") for k, v in bucket.returns.items()}
    bucket.returns = {k: v.replace("IRS990>", "IRS990PF>") for k, v in bucket.returns.items()}
    result = await ask("filings.search", name="oak foundation", state="NM")
    assert names(result) == ["OAK FOUNDATION"]
    assert result.data["matches_not_checked"] == 2
    # Only the start of a return is read to learn its state.
    reads = [r.headers.get("range") for r in bucket.asked if "XmlFiles" in str(r.url)]
    assert reads[0] == "bytes=0-7999"
    monkeypatch.setattr(nonprofit_filings, "_HEAD_BYTES", 40)
    assert names(await ask("filings.search", name="oak foundation", state="NM")) == names(result)


async def test_organization_that_stopped_filing(ask, bucket):
    bucket.index = index_of(older=small(bucket, ("OAK HOSPITAL", 90_000), year=2021))
    missing = await ask("filings.search", name="oak hospital")
    assert missing.data["total"] == 0 and "Set all_years to true" in missing.data["note"]
    found = await ask("filings.search", name="oak hospital", all_years=True)
    assert [f["tax_year"] for f in found.data["filings"]] == [2021]
    listed = await ask("filings.search", name="old", all_years=True)
    assert "Set all_years" not in listed.data["note"]


async def test_years_without_revenue_use_assets(ask, bucket):
    rows = small(bucket, ("ELM HOSPITAL", ""), ("BIG OAK HOSPITAL", ""), year=2011)
    rows[0]["TotalAssetsBkEOY"], rows[1]["TotalAssetsBkEOY"] = "90000", "9000000000"
    bucket.index = index_of(older=rows)
    result = await ask("filings.search", name="hospital", tax_year=2011)
    assert names(result) == ["BIG OAK HOSPITAL", "ELM HOSPITAL"]
    assert "Each row is the return for tax year 2011" in result.data["note"]
    assert "newest" not in result.data["note"]


async def test_older_years_leave_memory(ask, bucket, monkeypatch):
    async def reads(**options):
        before = len(bucket.asked)
        await ask("filings.search", name="oak", **options)
        return sum(r.url.path.endswith("parquet") for r in bucket.asked[before:])

    assert await reads(tax_year=2022) > 0 and await reads(tax_year=2022) == 0
    monkeypatch.setattr(nonprofit_filings, "_OLDER_SECONDS", 0)
    await reads(tax_year=2022)
    await asyncio.sleep(0.01)
    assert await reads(tax_year=2022) > 0
    await reads()
    await asyncio.sleep(0.01)
    assert await reads() == 0


# Which return counts


@pytest.mark.parametrize(
    ("first", "second", "used", "note"),
    [
        # The day in the number decides, not the digit before it.
        (("202521009349300101", ""), ("202502009349300102", ""), 1, "last one received"),
        (("202521009349300101", "Amended"), ("202502009349300102", ""), 1, "last one received"),
        (
            ("202521009349300101", ""),
            ("202511009349300102", "AddressChange, AmendedReturn"),
            1,
            "Two arrived on the same day, so the amended one is used.",
        ),
    ],
)
async def test_which_return_is_used(ask, bucket, first, second, used, note):
    rows = [
        row(OAK, object_id, "990", 2024, "2024-12-31", "OAK", status=status)
        for object_id, status in (first, second)
    ]
    for object_id, _ in (first, second):
        bucket.returns[object_id] = RETURNS[OAK_FIRST]
    bucket.index = index_of(*rows)
    filing = (await ask("officers.list", ein=OAK)).data["filing"]
    assert filing["object_id"] == (first, second)[used][0] and note in filing["return_used"]


# Values inside a return


async def one(ask, bucket, capability, form, body, extra="", old=False, **options):
    """Ask about one return, given in the names used since 2013 or the older ones."""
    text = filed(OAK, "OAK", form, 2024, body, extra=extra)
    if old:
        for new, name in {
            "<ReturnTypeCd>": "<ReturnType>",
            "</ReturnTypeCd>": "</ReturnType>",
            "TaxYr>": "TaxYear>",
        }.items():
            text = text.replace(new, name)
    bucket.returns[OAK_FIRST] = text
    return await ask(capability, object_id=OAK_FIRST, **options)


OFFICES = "".join(
    worker(name, title, 10)
    for name, title in (
        ("Ann Sample", "Chief Financial Officer"),
        ("Bob Sample", "Director"),
        ("Cy Sample", "Pres &amp; CEO"),
        ("Di Sample", "Chief Technology Off"),
        ("Hru Sample", "Chair"),
        ("Flo Sample", "Sr VP, Human Resources"),
    )
)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("cfo", ["Ann Sample"]),
        ("CEO", ["Cy Sample"]),
        ("chief executive", ["Cy Sample"]),
        ("chief executive officer", ["Cy Sample"]),
        ("cto", ["Di Sample"]),
        ("hr", ["Flo Sample"]),
        ("vice president", ["Flo Sample"]),
        ("svp", ["Flo Sample"]),
        ("direct", ["Bob Sample"]),
        ("ample", []),
    ],
)
async def test_titles_people_type(ask, bucket, query, expected):
    result = await one(ask, bucket, "officers.list", "990", OFFICES, query=query)
    assert names(result, "officers") == expected


async def test_people_in_the_field_for_firms(ask, bucket):
    board = "".join(
        block("Form990PartVIISectionAGrp", block("BusinessName", BusinessNameLine1Txt=name))
        for name in ("Ann Sample MD PA", "Sample Bank Trustee", "Bob Sample Health Dir")
    )
    result = await one(ask, bucket, "officers.list", "990", board)
    assert [p["is_person"] for p in result.data["officers"]] == [True, False, True]


async def test_pay_detail_needs_one_person_with_the_name(ask, bucket):
    people = worker("Ada Example", "CEO", 200000) + worker("Bea Sample", "COO", 1)
    ada = PAY.replace("</IRS990ScheduleJ>", "").replace("<IRS990ScheduleJ>", "")
    extra = block("IRS990ScheduleJ", ada, ada, ada.replace("ADA EXAMPLE", "Bea Sample"))
    result = await one(ask, bucket, "officers.list", "990", people, extra)
    first, second = result.data["officers"]
    assert first["pay_detail"] is None and second["pay_detail"]["bonus"] == 50000


@pytest.mark.parametrize(
    ("old", "revenue"),
    [
        (
            False,
            dict(TotalRevAndExpnssAmt=70, TotalNetInvstIncmAmt=30, TotalExpensesRevAndExpnssAmt=20),
        ),
        (
            True,
            dict(
                TotalRevenueAndExpenses=70,
                TotalNetInvestmentIncome=30,
                TotalExpensesRevAndExpnss=20,
            ),
        ),
    ],
)
async def test_foundation_columns(ask, bucket, old, revenue):
    body = block("AnalysisOfRevenueAndExpenses", **revenue)
    result = await one(ask, bucket, "organizations.get", "990PF", body, old=old)
    found = result.data["organizations"][0]["finances"]
    assert (found["revenue"], found["investment_income"], found["expenses"]) == (70, 30, 20)


@pytest.mark.parametrize(
    "tags",
    [
        ("OfficerDirTrstKeyEmplInfoGrp", "ContractorPaidOver50kCnt"),
        ("OfcrDirTrusteesKeyEmployeeInfo", "TotNumberOfCntrctPaidOver50k"),
    ],
)
async def test_foundation_contractor_count(ask, bucket, tags):
    body = block(tags[0], **{tags[1]: 4})
    result = await one(ask, bucket, "contractors.list", "990PF", body)
    assert result.data["filing"]["contractors_paid_over_threshold"] == 4
    assert "It reports 4 of them without names." in result.data["note"]


async def test_grants(ask, bucket):
    def recipient(name, cash, goods=0, **more):
        return block(
            "RecipientTable",
            block("RecipientBusinessName", BusinessNameLine1Txt=name),
            address("3 Oak Rd", "Waco", "TX", "76701"),
            CashGrantAmt=cash,
            NonCashAssistanceAmt=goods,
            **more,
        )

    extra = block(
        "IRS990ScheduleI",
        recipient("Elm Food Bank", 5, 900, RecipientEIN=ELM, PurposeOfGrantTxt="Meals"),
        recipient("Fir School", 800),
    )
    asked = (
        ask,
        bucket,
        "grants.list",
        "990",
        "<CYGrantsAndSimilarPaidAmt>1705</CYGrantsAndSimilarPaidAmt>",
    )
    result = await one(*asked, extra)
    first = result.data["grants"][0]
    assert names(result, "grants") == ["Elm Food Bank", "Fir School"]
    assert (first["amount"], first["cash_amount"], first["noncash_amount"]) == (905, 5, 900)
    assert (first["ein"], first["purpose"], first["status"]) == (ELM, "Meals", "paid")
    assert (first["is_person"], first["address"]["city"]) == (False, "Waco")
    assert first["id"] == f"{OAK_FIRST}:grant:1"
    filing = result.data["filing"]
    assert (filing["grants_paid"], filing["total_listed_paid"]) == (1705, 1705)
    award = result.primitives[0]
    assert (award.kind, award.amount, award.awarding_agency) == ("award", 905, "OAK")
    for query in ("meals", ELM, "food bank waco"):
        assert names(await one(*asked, extra, query=query), "grants")[0] == "Elm Food Bank"
    page = await one(*asked, extra, limit=1, offset=1)
    assert names(page, "grants") == ["Fir School"] and page.page.next_cursor is None
    none = await one(*asked)
    assert "It reports $1,705 of grants paid without names." in none.data["note"]


@pytest.mark.parametrize(
    ("paid", "later", "person", "amount"),
    [
        (
            "GrantOrContributionPdDurYrGrp",
            "GrantOrContriApprvForFutGrp",
            "RecipientPersonNm",
            "Amt",
        ),
        (
            "GrantOrContriPaidDuringYear",
            "GrantOrContriApprovedForFuture",
            "RecipientPersonName",
            "Amount",
        ),
    ],
)
async def test_foundation_grants(ask, bucket, paid, later, person, amount):
    home = address("7 Home Rd", "Santa Fe", "NM", "87501")
    body = block(
        "SupplementaryInformationGrp",
        block(paid, home, **{person: "Pia Sample", amount: 10}),
        block(later, home, **{person: "Elm Foundation", amount: 90}),
    )
    result = await one(ask, bucket, "grants.list", "990PF", body)
    later_one, first = result.data["grants"]
    assert (later_one["status"], later_one["is_person"]) == ("approved_for_later", False)
    assert (first["name"], first["status"], first["amount"]) == ("Pia Sample", "paid", 10)
    assert first["person_note"] == "This may be a private person."
    assert first["address_note"] == "This may be a home address."
    filing = result.data["filing"]
    assert (filing["total_listed_paid"], filing["total_listed_approved_for_later"]) == (10, 90)


@pytest.mark.parametrize("old", [False, True])
async def test_affiliates(ask, bucket, old):
    line = "BusinessNameLine1" if old else "BusinessNameLine1Txt"
    tags = (
        ("Form990ScheduleRPartI", "NameOfDisregardedEntity", "PrimaryActivity", "EOYAssets")
        if old
        else (
            "IdDisregardedEntitiesGrp",
            "DisregardedEntityName",
            "PrimaryActivitiesTxt",
            "EndOfYearAssetsAmt",
        )
    )
    entity = block(
        tags[0],
        block(tags[1], **{line: "Oak Homes LLC"}),
        address("3 Oak Rd", "Waco", "TX", "76701"),
        EIN=ELM,
        **{tags[2]: "Rentals", tags[3]: 500},
    )
    extra = block("IRS990ScheduleR", entity)
    result = await one(ask, bucket, "affiliates.list", "990", PLAIN, extra, query="rentals")
    row = result.data["affiliates"][0]
    assert (row["name"], row["relation"], row["ein"]) == ("Oak Homes LLC", "owned_entity", ELM)
    assert (row["activity"], row["assets"], row["address"]["city"]) == ("Rentals", 500, "Waco")
    assert result.primitives[0].identifiers["ein"] == ELM
    profile = await one(ask, bucket, "organizations.get", "990", PLAIN, extra)
    assert profile.data["organizations"][0]["affiliates_listed"] == 1
    none = await one(ask, bucket, "affiliates.list", "990", PLAIN)
    assert "no related organizations" in none.data["note"]


async def test_facilities(ask, bucket):
    place = address("4 Care Way", "Waco", "TX", "76701")

    def named(name):
        return block("BusinessName", BusinessNameLine1Txt=name)

    extra = block(
        "IRS990ScheduleH",
        block(
            "HospitalFacilitiesGrp",
            named("Oak Hospital"),
            place,
            LicensedHospitalInd="X",
            StateLicenseNum="0042",
        ),
        block(
            "OthHlthCareFcltsNotHospitalGrp",
            block("OthHlthCareFcltsGrp", named("Oak Imaging"), place, FacilityTxt="Scans"),
        ),
    )
    result = await one(ask, bucket, "facilities.list", "990", PLAIN, extra)
    first, second = result.data["facilities"]
    assert (first["name"], first["is_hospital"], first["features"]) == (
        "Oak Hospital",
        True,
        ["licensed"],
    )
    assert (first["state_license"], first["id"]) == ("0042", f"{OAK_FIRST}:facility:1")
    assert (second["is_hospital"], second["type"]) == (False, "Scans")
    assert result.primitives[0].address == "4 Care Way, Waco, TX 76701"
    scans = await one(ask, bucket, "facilities.list", "990", PLAIN, extra, query="scans")
    assert names(scans, "facilities") == ["Oak Imaging"]


async def test_x1_a_page_on_another_site_is_no_website_of_a_hospital(ask, bucket):
    page = "https://www.facebook.com/oakhospital"
    extra = block(
        "IRS990ScheduleH",
        *(
            block(
                "HospitalFacilitiesGrp",
                block("BusinessName", BusinessNameLine1Txt="Oak Hospital"),
                WebsiteAddressTxt=site,
            )
            for site in (page, "www.oak.example.org", "N/A")
        ),
    )
    result = await one(ask, bucket, "facilities.list", "990", PLAIN, extra)
    keys = ("website", "web_page", "website_text")
    assert [tuple(row[key] for key in keys) for row in result.data["facilities"]] == [
        (None, page, None),
        ("www.oak.example.org", None, None),
        (None, None, None),
    ]


async def test_program_revenue_and_principal_officer(ask, bucket):
    body = address("6 Lead Rd", "Austin", "TX", "78701") + block(
        "ProgramServiceRevenueGrp", Desc="Rent", BusinessCd=531110, TotalRevenueColumnAmt=88
    )
    row = (await one(ask, bucket, "organizations.get", "990", body)).data["organizations"][0]
    assert row["program_revenue"] == [
        {"description": "Rent", "business_code": "531110", "amount": 88}
    ]
    assert row["principal_officer_address"]["street"] == "6 Lead Rd"
    assert row["principal_officer_address_note"] == "This may be a home address."


async def test_grant_contact(ask, bucket):
    contact = block(
        "ApplicationSubmissionInfoGrp",
        address("7 Home Rd", "Santa Fe", "NM", "87501"),
        RecipientPersonNm="Pia Sample",
        RecipientPhoneNum="5055550100",
        RecipientEmailAddressTxt="grants@example.org",
        SubmissionDeadlinesTxt="May 1",
    )
    body = block("SupplementaryInformationGrp", contact)
    row = (await one(ask, bucket, "organizations.get", "990PF", body)).data["organizations"][0]
    assert row["grant_applications"]["gives_only_to_chosen_charities"] is False
    found = row["grant_applications"]["contacts"][0]
    assert (found["name"], found["phone"], found["email"], found["deadlines"]) == (
        "Pia Sample",
        "5055550100",
        "grants@example.org",
        "May 1",
    )
    assert found["address_note"] == "This may be a home address."


@pytest.mark.parametrize(
    ("capability", "key", "row"),
    [
        ("officers.list", "officers", worker("Ann Sample", "Director", 10)),
        ("contractors.list", "contractors", vendor("Sample Roofing", "Roofs", 10)),
    ],
)
async def test_rows_without_a_readable_name_are_an_error(ask, bucket, capability, key, row):
    assert (await one(ask, bucket, capability, "990", "<MissionDesc />")).data[key] == []
    none = row.replace("Ann Sample", "NONE").replace("Sample Roofing", "N/A")
    assert (await one(ask, bucket, capability, "990", none)).data[key] == []
    changed = row.replace("PersonNm>", "FullNm>").replace("BusinessNameLine1Txt>", "FirmNm>")
    with pytest.raises(UpstreamError, match="not evidence"):
        await one(ask, bucket, capability, "990", changed)
