from __future__ import annotations

import asyncio
import csv
import io
import re
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, PergamonError, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import sba_loans
from pergamon.providers.sba_loans import build_adapters

SEARCH, RANK, PPP = "loans.search", "loans.rank", "ppp_loans.search"
FOLDER = "/sites/default/files/uploaded_resources/"
NEW_7A = f"{FOLDER}FOIA_7a_FY2020_Present_asof_260930.csv"
OLD_7A = f"{FOLDER}FOIA_7a_FY2010_FY2019_asof_260930.csv"
NEW_504 = f"{FOLDER}FOIA_504_FY2010_Present_asof_260930.csv"
PPP_FILE = "/sites/default/files/distribution/SBA-OCA-2022-07-001/public_150k_plus_240930.csv"
LOAN_PAGE = "/dataset/7a-504-foia"
PPP_PAGE = "/dataset/ppp-foia"

COLUMNS_7A = (
    "AsOfDate Program LocationID BorrName BorrStreet BorrCity BorrState BorrZip BankName "
    "BankFDICNumber BankNCUANumber BankStreet BankCity BankState BankZip GrossApproval "
    "SBAGuaranteedApproval ApprovalDate ApprovalFY FirstDisbursementDate ProcessingMethod "
    "InitialInterestRate FixedorVariableInterestInd TermInMonths NaicsCode NaicsDescription "
    "FranchiseCode FranchiseName ProjectCounty ProjectState SBADistrictOffice "
    "CongressionalDistrict BusinessType BusinessAge LoanStatus PaidInFullDate ChargeOffDate "
    "GrossChargeOffAmount RevolverStatus JobsSupported CollateralInd SoldSecMrktInd"
).split()
COLUMNS_504 = (
    "AsOfDate Program LocationID BorrName BorrStreet BorrCity BorrState BorrZip CDC_Name "
    "CDC_Street CDC_City CDC_State CDC_Zip ThirdPartyLender_Name ThirdPartyLender_City "
    "ThirdPartyLender_State ThirdPartyDollars GrossApproval ApprovalDate ApprovalFY "
    "FirstDisbursementDate ProcessingMethod TermInMonths NaicsCode NaicsDescription "
    "FranchiseCode FranchiseName ProjectCounty ProjectState SBADistrictOffice "
    "CongressionalDistrict BusinessType BusinessAge LoanStatus PaidInFullDate ChargeOffDate "
    "GrossChargeOffAmount JobsSupported CollateralInd"
).split()
COLUMNS_PPP = (
    "LoanNumber DateApproved SBAOfficeCode ProcessingMethod BorrowerName BorrowerAddress "
    "BorrowerCity BorrowerState BorrowerZip LoanStatusDate LoanStatus Term SBAGuarantyPercentage "
    "InitialApprovalAmount CurrentApprovalAmount UndisbursedAmount FranchiseName "
    "ServicingLenderLocationID ServicingLenderName ServicingLenderAddress ServicingLenderCity "
    "ServicingLenderState ServicingLenderZip RuralUrbanIndicator HubzoneIndicator LMIIndicator "
    "BusinessAgeDescription ProjectCity ProjectCountyName ProjectState ProjectZip CD JobsReported "
    "NAICSCode Race Ethnicity UTILITIES_PROCEED PAYROLL_PROCEED MORTGAGE_INTEREST_PROCEED "
    "RENT_PROCEED REFINANCE_EIDL_PROCEED HEALTH_CARE_PROCEED DEBT_INTEREST_PROCEED BusinessType "
    "OriginatingLenderLocationID OriginatingLender OriginatingLenderCity OriginatingLenderState "
    "Gender Veteran NonProfit ForgivenessAmount ForgivenessDate"
).split()


@pytest.fixture(autouse=True)
def _small_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real sizes would put every made-up file into one block."""
    monkeypatch.setattr(sba_loans, "_BLOCK_BYTES", 2_000)
    monkeypatch.setattr(sba_loans, "_ROW_ROOM", 1_600)
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


def loan_7a(day: str, name: str, **changes: str) -> dict[str, str]:
    row = dict.fromkeys(COLUMNS_7A, "") | {
        "AsOfDate": "2026-09-30",
        "Program": " 7A",
        "LocationID": "0000001",
        "BorrName": name,
        "BorrStreet": "1 Example St",
        "BorrCity": "AUSTIN",
        "BorrState": "TX",
        "BorrZip": "78701",
        "BankName": "Example Bank, National Association",
        "BankFDICNumber": "00001",
        "BankStreet": "2 Bank St",
        "BankCity": "Dallas",
        "BankState": "TX",
        "BankZip": "75201",
        "GrossApproval": "100000.0",
        "SBAGuaranteedApproval": "75000.0",
        "ApprovalDate": day,
        "ApprovalFY": str(int(day[:4]) + (day[5:7] >= "10")),
        "ProcessingMethod": "Preferred Lenders Program",
        "InitialInterestRate": "9.25",
        "FixedorVariableInterestInd": "V",
        "TermInMonths": "120.0",
        "NaicsCode": "722511",
        "NaicsDescription": "Full-Service Restaurants ",
        "ProjectCounty": "TRAVIS",
        "ProjectState": "TX",
        "SBADistrictOffice": "SAN ANTONIO DISTRICT OFFICE",
        "CongressionalDistrict": "21",
        "BusinessType": "CORPORATION",
        "BusinessAge": "Existing or more than 2 years old",
        "LoanStatus": "EXEMPT",
        "GrossChargeOffAmount": "0.0",
        "RevolverStatus": "N",
        "JobsSupported": "5.0",
        "CollateralInd": "Y",
    }
    assert row.keys() >= changes.keys()
    return row | changes


def loan_504(day: str, name: str, **changes: str) -> dict[str, str]:
    base = loan_7a(day, name)
    row = {column: base.get(column, "") for column in COLUMNS_504} | {
        "Program": "504",
        "CDC_Name": "Sample Development Company",
        "CDC_Street": "3 Sample St",
        "CDC_City": "Waco",
        "CDC_State": "TX",
        "CDC_Zip": "76701",
        "ThirdPartyLender_Name": "Example Bank, National Association",
        "ThirdPartyLender_City": "Dallas",
        "ThirdPartyLender_State": "TX",
        "ThirdPartyDollars": "1.25E7",
        "GrossApproval": "900000.0",
        "TermInMonths": "300.0",
    }
    assert row.keys() >= changes.keys()
    return row | changes


def loan_ppp(state: str, name: str, **changes: str) -> dict[str, str]:
    row = dict.fromkeys(COLUMNS_PPP, "") | {
        "LoanNumber": "1000000000",
        "DateApproved": "04/15/2020",
        "SBAOfficeCode": "0100",
        "ProcessingMethod": "PPP",
        "BorrowerName": name,
        "BorrowerAddress": "1 Example St",
        "BorrowerCity": "Cheyenne",
        "BorrowerState": state,
        "BorrowerZip": "82001-1234",
        "LoanStatusDate": "03/01/2021",
        "LoanStatus": "Paid in Full",
        "Term": "24",
        "SBAGuarantyPercentage": "100",
        "InitialApprovalAmount": "200000",
        "CurrentApprovalAmount": "190000.5",
        "UndisbursedAmount": "0",
        "ServicingLenderLocationID": "1",
        "ServicingLenderName": "Example Bank",
        "RuralUrbanIndicator": "R",
        "HubzoneIndicator": "N",
        "LMIIndicator": "Y",
        "BusinessAgeDescription": "Existing or more than 2 years old",
        "ProjectCountyName": "LARAMIE",
        "ProjectState": state,
        "CD": f"{state}-00",
        "JobsReported": "20",
        "NAICSCode": "722511",
        "Race": "Unanswered",
        "Ethnicity": "Unknown/NotStated",
        "PAYROLL_PROCEED": "190000.5",
        "UTILITIES_PROCEED": "1",
        "BusinessType": "Corporation",
        "OriginatingLender": "Sample Fintech",
        "Gender": "Unanswered",
        "Veteran": "Unanswered",
        "ForgivenessAmount": "191000.25",
        "ForgivenessDate": "02/28/2021",
    }
    assert row.keys() >= changes.keys()
    return row | changes


def as_csv(columns: list[str], rows: list[dict[str, str]], quote: bool = True) -> bytes:
    out = io.StringIO()
    quoting = csv.QUOTE_ALL if quote else csv.QUOTE_MINIMAL
    end = "\n" if quote else "\r\n"
    writer = csv.DictWriter(out, columns, quoting=quoting, lineterminator=end)
    out.write(",".join(columns) + end)
    writer.writerows(rows)
    return out.getvalue().encode()


NEW_LOANS = [
    loan_7a("2020-03-02", "Pinyon Tacos LLC", FranchiseName="SUBWAY SANDWICH SHOP"),
    loan_7a("2022-06-01", "Quiet Harbor Dental PLLC", NaicsCode="621210",
            NaicsDescription="Offices of Dentists", LoanStatus="CHGOFF",
            ChargeOffDate="2024-05-06", GrossChargeOffAmount="1234.5"),
    loan_7a("2025-09-30", "Too Early By A Day Inc"),
    loan_7a("2025-10-01", "First Day Diner LLC", BorrCity="Saint Louis", BorrState="MO",
            BorrZip="63101", ProjectCounty="SAINT LOUIS CITY", ProjectState="MO"),
    loan_7a("2025-11-05", "Bob&#39;s Grill &amp; Bar", FranchiseName="Jersey Mike\u2019s Subs",
            FranchiseCode="S0901", GrossApproval="400000.0", JobsSupported="12.0",
            BusinessAge="Startup, Loan Funds will Open Business",
            BankName="U.S. Bank, National Association", BankCity="Cincinnati", BankState="OH"),
    loan_7a("2025-12-24", "O'Zorb Roofing Company", NaicsCode="238160",
            NaicsDescription="Roofing Contractors", BorrStreet="5 Line\nBreak Rd",
            BusinessAge="Change of Ownership", GrossApproval="2500000.0", JobsSupported="40.0",
            BankName="U.S. Bank, National Association", BankCity="Cincinnati", BankState="OH"),
    loan_7a("2026-01-15", "Zelda Quibble", BusinessType="INDIVIDUAL", BorrZip="78702",
            NaicsCode="484121", NaicsDescription="General Freight Trucking, Long-Distance",
            GrossApproval="50000.0", JobsSupported="0.0", LoanStatus="COMMIT"),
    loan_7a("2026-02-02", "Never Happened LLC", LoanStatus="CANCLD"),
    loan_7a("2026-03-03", "J & J Sample Fuel Corp.", BankName="US Metro Example Bank",
            BankFDICNumber="", BankNCUANumber="00009", LocationID="0000002",
            NaicsCode="457110", NaicsDescription="Gasoline Stations with Convenience Stores"),
    loan_7a("2026-03-03", "J & J Sample Fuel Corp.", BankName="US Metro Example Bank",
            BankFDICNumber="", BankNCUANumber="00009", LocationID="0000002",
            NaicsCode="457110", NaicsDescription="Gasoline Stations with Convenience Stores"),
    loan_7a("2026-09-30", "Serv Pro of Nowhere", FranchiseName="Servpro", FranchiseCode="S1555",
            BorrCity="El Paso", NaicsCode="562910", NaicsDescription="Remediation Services",
            ProjectCounty="EL PASO", FirstDisbursementDate="2026-09-30", RevolverStatus="Y",
            SoldSecMrktInd="Y", LoanStatus="P I F", PaidInFullDate="2026-09-30"),
]  # fmt: skip
OLD_LOANS = [
    loan_7a("2009-10-01", "Olden Bakery Inc", NaicsCode="311811", NaicsDescription=""),
    loan_7a("2015-05-05", "L&apos;Zorbel Farms", BusinessAge="New, Less than 1 Year old"),
    loan_7a("2019-09-30", "Last Old Loan LLC"),
]
LOANS_504 = [
    loan_504("2010-01-04", "Early Building LLC"),
    loan_504("2026-04-04", "Hilltop Inn LP", NaicsCode="721110",
             NaicsDescription="Hotels (except Casino Hotels) and Motels",
             FranchiseName="TEMPORARY FRANCHISES", LoanStatus="NOT FUNDED"),
]  # fmt: skip
PPP_LOANS = [
    loan_ppp("", "No State Listed Inc"),
    loan_ppp("AK", "Northern Sample Inc"),
    loan_ppp("AK", "Second Sample Inc"),
    loan_ppp("WY", "Prairie Diner LLC", LoanNumber="1000000003", JobsReported="75"),
    loan_ppp("WY", "Prairie Diner LLC", LoanNumber="1000000004", JobsReported="61",
             ProcessingMethod="PPS", DateApproved="02/01/2021", ForgivenessAmount="",
             ForgivenessDate="", LoanStatus="Exemption 4", LoanStatusDate=""),
    loan_ppp("WY", "Zelda Quibble", LoanNumber="1000000005", BusinessType="Sole Proprietorship",
             NAICSCode="484110", Gender="Female Owned", Veteran="Veteran", JobsReported=""),
    loan_ppp("WY", "Laramie Helpers", LoanNumber="1000000006", BorrowerCity="Laramie",
             BusinessType="501(c)3 @ Non Profit", NonProfit="Y", JobsReported="500",
             CurrentApprovalAmount="5000000", BorrowerZip="82070"),
]  # fmt: skip


def page(*paths: str) -> bytes:
    links = "".join(f'<a href="{path}">file</a>' for path in paths)
    return f"<html><main>{links}</main></html>".encode()


class Site:
    """data.sba.gov with byte ranges, and a log of what was asked."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {
            LOAN_PAGE: page(NEW_504, OLD_7A, "https://data.sba.gov" + NEW_7A),
            PPP_PAGE: page(PPP_FILE, PPP_FILE.replace("150k_plus", "up_to_150k_1")),
            NEW_7A: as_csv(COLUMNS_7A, NEW_LOANS),
            OLD_7A: as_csv(COLUMNS_7A, OLD_LOANS),
            NEW_504: as_csv(COLUMNS_504, LOANS_504),
            PPP_FILE: as_csv(COLUMNS_PPP, PPP_LOANS, quote=False).replace(b"@", b"\xbf"),
        }
        self.asked: list[tuple[str, int, int]] = []
        self.etags: list[str] = []
        self.ranges = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.sba.gov"
        path = request.url.path
        if path not in self.files:
            return httpx.Response(404)
        content = self.files[path]
        found = re.fullmatch(r"bytes=(\d+)-(\d+)", request.headers.get("range", ""))
        self.asked.append((path, *(map(int, found.groups()) if found else (0, 0))))
        if not found or not self.ranges:
            return httpx.Response(200, content=content)
        assert request.headers["accept-encoding"] == "identity"
        start, end = int(found[1]), min(int(found[2]), len(content) - 1)
        assert start < len(content)
        headers = {
            "content-range": f"bytes {start}-{end}/{len(content)}",
            "etag": self.etags.pop(0) if self.etags else '"one"',
        }
        return httpx.Response(206, content=content[start : end + 1], headers=headers)


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
async def adapter(site: Site, settings: Settings):
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    yield build_adapters(settings, http)[0]
    await http.close()


async def names(adapter: Any, capability: str = SEARCH, **options: object) -> list[str]:
    result = await call_adapter(adapter, capability, {"limit": 100, **options})
    assert result.data["total"] == len(result.data["loans"])
    return [loan["borrower_name"] for loan in result.data["loans"]]


async def test_newest_loans_come_first_and_the_answer_names_its_files(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"limit": 3})
    data = result.data
    assert [loan["borrower_name"] for loan in data["loans"]] == [
        "Serv Pro of Nowhere",
        "Hilltop Inn LP",
        "J & J Sample Fuel Corp.",
    ]
    assert (data["count"], data["total"], data["as_of"]) == (3, 8, "2026-09-30")
    assert data["total_amount"] == 100000 * 4 + 400000 + 2500000 + 50000 + 900000
    assert data["total_jobs_supported"] == 5 * 5 + 12 + 40
    assert data["period"] == {"from": "2025-10-01", "to": "2026-09-30"}
    assert "Loans approved from 2025-10-01 to 2026-09-30 were read." in data["note"]
    assert "That is 12 months." in data["note"]
    assert "1 more fit but were cancelled." in data["note"]
    assert result.page.total == 8 and result.page.next_cursor == "3"
    assert result.source_urls == [
        f"https://data.sba.gov{path}" for path in (LOAN_PAGE, NEW_504, NEW_7A)
    ]
    rest = await call_adapter(adapter, SEARCH, {"limit": 100, "offset": 3})
    assert len(rest.data["loans"]) == 5 and rest.page.next_cursor is None
    past = await call_adapter(adapter, SEARCH, {"offset": 50})
    assert past.data["loans"] == [] and "offset is past the last of 8 loans" in past.data["note"]


async def test_a_7a_loan_keeps_every_published_field(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"company": "servpro"})
    assert result.data["loans"] == [
        {
            "program": "7(a)",
            "borrower_name": "Serv Pro of Nowhere",
            "street": "1 Example St",
            "city": "El Paso",
            "state": "TX",
            "zip": "78701",
            "loan_amount": 100000,
            "sba_guaranteed_amount": 75000,
            "approval_date": "2026-09-30",
            "approval_fiscal_year": 2026,
            "first_paid_out_date": "2026-09-30",
            "initial_interest_rate_percent": 9.25,
            "interest_type": "variable",
            "term_months": 120,
            "is_revolving": True,
            "jobs_supported": 5,
            "naics_code": "562910",
            "industry": "Remediation Services",
            "franchise": "Servpro",
            "franchise_code": "S1555",
            "lender": "Example Bank, National Association",
            "lender_id": "0000001",
            "lender_street": "2 Bank St",
            "lender_city": "Dallas",
            "lender_state": "TX",
            "lender_zip": "75201",
            "lender_fdic_number": "00001",
            "lender_ncua_number": None,
            "paid_in_full_date": "2026-09-30",
            "charge_off_date": None,
            "charged_off_amount": 0,
            "business_type": "CORPORATION",
            "business_age": "Existing or more than 2 years old",
            "loan_type": "Preferred Lenders Program",
            "has_collateral": True,
            "sold_to_investors": True,
            "project_county": "EL PASO",
            "project_state": "TX",
            "congressional_district": "21",
            "sba_district_office": "SAN ANTONIO DISTRICT OFFICE",
            "status": "paid_in_full",
            "status_code": "P I F",
            "as_of": "2026-09-30",
        }
    ]
    award = result.primitives[0]
    assert award.kind == "award"
    assert award.title == "Serv Pro of Nowhere, 7(a) loan of $100,000"
    assert (award.recipient_name, award.recipient_location) == (
        "Serv Pro of Nowhere",
        "El Paso, TX",
    )
    assert (award.amount, award.currency) == (100000, "USD")
    assert award.start_date.isoformat() == "2026-09-30T00:00:00+00:00"
    assert award.id.startswith("sba-loans:7(a):2026-09-30:")


async def test_a_504_loan_shows_the_development_company_and_the_bank(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"program": "504"})
    loan = result.data["loans"][0]
    assert result.data["total"] == 1 and loan["program"] == "504"
    assert (loan["lender"], loan["lender_city"], loan["lender_zip"]) == (
        "Sample Development Company",
        "Waco",
        "76701",
    )
    assert loan["first_mortgage_bank"] == "Example Bank, National Association"
    assert loan["first_mortgage_amount"] == 12_500_000
    assert (loan["loan_amount"], loan["status"]) == (900000, "not_paid_out")
    assert "sba_guaranteed_amount" not in loan and "initial_interest_rate_percent" not in loan
    assert not any(NEW_7A in url for url in result.source_urls)


async def test_equal_rows_stay_separate_loans(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"company": "J&J Sample Fuel"})
    ids = [item.id for item in result.primitives]
    assert result.data["total"] == 2 and len(set(ids)) == 2 and ids[1] == f"{ids[0]}:2"


@pytest.mark.parametrize("size", [1_700, 2_000, 2_311, 5_000, 90_000])
async def test_any_period_finds_every_loan_wherever_a_part_ends(
    site, adapter, monkeypatch, size
) -> None:
    days = [date(2021, 1, 1) + timedelta(days=n // 3) for n in range(90)]
    rows = [loan_7a(day.isoformat(), f"Company {n} LLC") for n, day in enumerate(days)]
    rows[40]["BorrStreet"] = 'Suite "9",\n2 Broken St'
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    monkeypatch.setattr(sba_loans, "_BLOCK_BYTES", size)
    for first, last in ((0, 29), (0, 0), (29, 29), (13, 14), (5, 20), (28, 29)):
        low, high = days[0] + timedelta(days=first), days[0] + timedelta(days=last)
        wanted = [f"Company {n} LLC" for n, day in enumerate(days) if low <= day <= high]
        found = await names(adapter, program="7a", approved_from=str(low), approved_to=str(high))
        assert sorted(found) == sorted(wanted)


async def test_a_row_on_the_very_edge_of_a_part_is_kept(site, adapter, monkeypatch) -> None:
    head = as_csv(COLUMNS_7A, [])
    rows = [loan_7a("2026-01-01", f"Edge {n} LLC") for n in range(9)]
    width = len(as_csv(COLUMNS_7A, rows[:1])) - len(head)
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    # The second part starts on the first byte of the row called Edge 3.
    for shift in (-1, 0, 1):
        monkeypatch.setattr(sba_loans, "_BLOCK_BYTES", len(head) + 3 * width + shift)
        assert len(await names(adapter, program="7a")) == 9
        adapter.memory, adapter.blocks = sba_loans.Memory(), sba_loans.Memory()


async def test_only_the_needed_part_of_a_file_is_read(site, adapter) -> None:
    rows = [
        loan_7a((date(2020, 1, 1) + timedelta(days=6 * n)).isoformat(), f"Company {n} LLC")
        for n in range(400)
    ]
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    found = await names(adapter, program="7a", approved_from="2023-03-01", approved_to="2023-03-31")
    assert len(found) == 5
    read = sum(end - start for path, start, end in site.asked if path == NEW_7A)
    assert read < len(site.files[NEW_7A]) / 3
    assert {path for path, *_ in site.asked} == {LOAN_PAGE, NEW_7A}
    before = len(site.asked)
    await names(adapter, program="7a", approved_from="2023-03-01", approved_to="2023-03-31")
    assert len(site.asked) == before


async def test_kept_parts_are_dropped_when_they_grow_too_large(site, adapter, monkeypatch) -> None:
    await names(adapter)
    assert adapter.kept_bytes > 0
    monkeypatch.setattr(sba_loans, "_KEPT_BYTES", 0)
    before, kept = len(site.asked), adapter.kept_bytes
    await names(adapter)
    assert len(site.asked) > before and adapter.kept_bytes == kept


async def test_calls_that_arrive_together_share_one_read(site, adapter) -> None:
    await asyncio.gather(*(names(adapter) for _ in range(4)))
    assert len(site.asked) == len(set(site.asked))


async def test_a_period_can_span_two_files_and_old_loans(site, adapter) -> None:
    found = await names(adapter, approved_from="2019-09-01", approved_to="2020-03-31")
    assert found == ["Pinyon Tacos LLC", "Last Old Loan LLC"]
    assert await names(adapter, approved_from="2009-01-01", approved_to="2010-02-01") == [
        "Early Building LLC",
        "Olden Bakery Inc",
    ]
    result = await call_adapter(
        adapter, SEARCH, {"approved_from": "2009-01-01", "approved_to": "2009-12-31"}
    )
    assert "The files start at 2009-10-01" in result.data["note"]
    assert result.data["period"]["from"] == "2009-10-01"


async def test_a_company_search_covers_seven_years(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"company": "Pinyon Tacos"})
    assert result.data["total"] == 1
    assert result.data["period"] == {"from": "2019-10-01", "to": "2026-09-30"}
    assert "look at earlier years" in result.data["note"]
    with pytest.raises(InvalidOptions, match="at most 7 years"):
        await names(adapter, approved_from="2019-09-30")


async def test_a_date_after_the_files_end_says_so(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"approved_from": "2026-12-01"})
    assert result.data["total"] == 0
    assert "The files stop at 2026-09-30" in result.data["note"]
    assert "were read" not in result.data["note"].split("The files stop")[0]


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("SERVPRO", "Serv Pro of Nowhere"),
        ("serv-pro", "Serv Pro of Nowhere"),
        ("ozorb roofing co", "O'Zorb Roofing Company"),
        ("Roofing O'Zorb", "O'Zorb Roofing Company"),
        ("Bobs Grill and Bar", "Bob's Grill & Bar"),
        ("quiet harbour", None),
        ("Quibble, Zelda", "Zelda Quibble"),
        ("quiet harbor dentals", "Quiet Harbor Dental PLLC"),
        ("the hilltop inn", "Hilltop Inn LP"),
        ("hilltop inns", "Hilltop Inn LP"),
        ("illtop", None),
        ("J Fuel", None),
    ],
)
async def test_company_names_match_however_they_are_typed(adapter, typed, expected) -> None:
    assert await names(adapter, company=typed) == ([expected] if expected else [])


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"city": "St. Louis"}, ["First Day Diner LLC"]),
        ({"city": "saint louis, MO"}, ["First Day Diner LLC"]),
        ({"county": "St Louis City County, Missouri"}, ["First Day Diner LLC"]),
        ({"state": "missouri"}, ["First Day Diner LLC"]),
        ({"city": "elpaso"}, ["Serv Pro of Nowhere"]),
        ({"county": "el paso county"}, ["Serv Pro of Nowhere"]),
        ({"zip": "78702-1111"}, ["Zelda Quibble"]),
        ({"zip": "631"}, ["First Day Diner LLC"]),
        ({"naics": "238"}, ["O'Zorb Roofing Company"]),
        ({"industry": "roofers"}, ["O'Zorb Roofing Company"]),
        ({"industry": "trucking"}, ["Zelda Quibble"]),
        ({"industry": "freight long distance"}, ["Zelda Quibble"]),
        ({"industry": "hotels"}, ["Hilltop Inn LP"]),
        ({"industry": "transportation"}, ["Zelda Quibble"]),
        ({"industry": "convenience stores"}, ["J & J Sample Fuel Corp."] * 2),
        ({"franchise": "jersey mikes"}, ["Bob's Grill & Bar"]),
        ({"lender": "US Bank", "min_jobs": 20}, ["O'Zorb Roofing Company"]),
        ({"lender": "US Bank NA"}, ["O'Zorb Roofing Company", "Bob's Grill & Bar"]),
        ({"lender": "example bank", "program": "504"}, ["Hilltop Inn LP"]),
        ({"lender": "sample development"}, ["Hilltop Inn LP"]),
        ({"min_amount": 400000, "max_amount": 900000}, ["Hilltop Inn LP", "Bob's Grill & Bar"]),
        ({"min_jobs": 12, "max_jobs": 12}, ["Bob's Grill & Bar"]),
        ({"max_jobs": 0}, ["Zelda Quibble"]),
        ({"business_age": "startup"}, ["Bob's Grill & Bar"]),
        ({"business_age": "change_of_ownership"}, ["O'Zorb Roofing Company"]),
        ({"status": "cancelled"}, ["Never Happened LLC"]),
        ({"status": "not_paid_out"}, ["Hilltop Inn LP", "Zelda Quibble"]),
        ({"status": "paid_in_full"}, ["Serv Pro of Nowhere"]),
        ({"approved_from": "2022-01-01", "approved_to": "2022-12-31", "status": "charged_off"},
         ["Quiet Harbor Dental PLLC"]),
    ],
)  # fmt: skip
async def test_filters(adapter, options, expected) -> None:
    assert await names(adapter, **options) == expected


async def test_web_codes_in_a_name_do_not_hide_it(adapter) -> None:
    period = {"approved_from": "2015-01-01", "approved_to": "2015-12-31"}
    for typed in ("LZorbel", "l'zorbel farm"):
        assert await names(adapter, company=typed, **period) == ["L'Zorbel Farms"]
    assert await names(adapter, business_age="new", **period) == ["L'Zorbel Farms"]
    assert await names(adapter, business_age="existing", **period) == []
    assert len(await names(adapter, business_age="existing")) == 6


async def test_sort_orders(adapter) -> None:
    assert (await names(adapter, sort="largest"))[:2] == [
        "O'Zorb Roofing Company",
        "Hilltop Inn LP",
    ]
    assert (await names(adapter, sort="most_jobs"))[:2] == [
        "O'Zorb Roofing Company",
        "Bob's Grill & Bar",
    ]


async def test_matched_names_show_what_a_typed_name_covers(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"lender": "example bank", "industry": "hotel"})
    assert result.data["names_matched"] == {
        "industry": {"Hotels (except Casino Hotels) and Motels": 1},
        "lender": {"Example Bank, National Association": 1},
    }


@pytest.mark.parametrize(
    ("options", "words"),
    [
        ({"franchise": "Servpo"}, ["Of those, 0 fit franchise Servpo.", "look close: Servpro."]),
        ({"franchise": "Zorbmart"}, ["Try the brand as company."]),
        ({"state": "MO", "city": "Saint Lewis"}, ["1 fit state MO", "close: Saint Louis."]),
        ({"industry": "zorbing"}, ["Try naics with an industry code."]),
        ({"state": "Guam", "city": "Yigo"}, ["10 loans were read. Of those, 0 fit state GU."]),
        ({"company": "Never Happened"}, ["No loan fits.", "1 more fit but were cancelled."]),
        ({"naics": "722110"}, ["loans can have 722511 in place of 722110."]),
        ({"company": "Zorbulon Quux"}, ["Try fewer words of the name."]),
    ],
)
async def test_an_empty_answer_says_why(adapter, options, words) -> None:
    result = await call_adapter(adapter, SEARCH, {"approved_from": "2025-09-01", **options})
    assert result.data["total"] == 0 and result.primitives == []
    for each in words:
        assert each in result.data["note"]
    assert "fit city Yigo" not in result.data["note"]


@pytest.mark.parametrize(
    ("name", "kind", "labelled"),
    [
        ("Zelda Quibble", "INDIVIDUAL", True),
        ("John Zorbman", "CORPORATION", True),
        ("Zelda Quibble LLC", "INDIVIDUAL", False),
        ("Prairie Diner", "CORPORATION", False),
    ],
)
async def test_a_borrower_who_may_be_a_person_is_labelled(
    site, adapter, name, kind, labelled
) -> None:
    site.files[NEW_7A] = as_csv(COLUMNS_7A, [loan_7a("2026-01-01", name, BusinessType=kind)])
    result = await call_adapter(adapter, SEARCH, {"program": "7a"})
    assert ("borrower_label" in result.data["loans"][0]) is labelled


async def test_rank_lenders(adapter) -> None:
    result = await call_adapter(adapter, RANK, {"limit": 2, "sort": "amount"})
    data = result.data
    assert data["groups"][0] == {
        "rank": 1,
        "lender": "U.S. Bank, National Association",
        "city": "Cincinnati",
        "state": "OH",
        "lender_id": "0000001",
        "lender_fdic_number": "00001",
        "loans": 2,
        "loans_by_program": {"7(a)": 2},
        "percent_of_loans": 25.0,
        "total_amount": 2900000,
        "average_amount": 1450000,
        "jobs_supported": 52,
        "charged_off_loans": 0,
        "newest_approval_date": "2025-12-24",
    }
    assert data["groups"][1]["lender"] == "Sample Development Company"
    assert (data["total"], data["loans_that_fit"], result.page.next_cursor) == (4, 8, "2")
    item = result.primitives[0]
    assert (item.kind, item.value, item.unit) == ("observation", 2, "loans")
    assert item.title == "U.S. Bank, National Association: 2 SBA loans"
    second = await call_adapter(adapter, RANK, {"limit": 2, "offset": 2, "sort": "amount"})
    assert [group["rank"] for group in second.data["groups"]] == [3, 4]


@pytest.mark.parametrize(
    ("options", "first"),
    [
        ({"group_by": "lender"}, {"lender": "Example Bank, National Association", "loans": 3}),
        ({"group_by": "lender", "sort": "jobs"}, {"jobs_supported": 52}),
        ({"group_by": "state"}, {"state": "TX", "loans": 7}),
        ({"group_by": "city", "state": "MO"}, {"city": "Saint Louis", "state": "MO"}),
        ({"group_by": "county"}, {"county": "TRAVIS", "state": "TX", "loans": 6}),
        ({"group_by": "zip"}, {"zip": "78701", "loans": 6}),
        ({"group_by": "industry"}, {"naics_code": "722511", "loans": 2}),
        ({"group_by": "industry", "sort": "amount"}, {"industry": "Roofing Contractors"}),
        ({"group_by": "first_mortgage_bank"}, {"percent_of_loans": 100.0, "loans": 1}),
        ({"approved_from": "2022-01-01", "approved_to": "2022-12-31"}, {"charged_off_loans": 1}),
    ],
)
async def test_rank_by_each_group(adapter, options, first) -> None:
    result = await call_adapter(adapter, RANK, options)
    assert first.items() <= result.data["groups"][0].items()


async def test_rank_brands_leaves_out_loans_with_no_brand(adapter) -> None:
    result = await call_adapter(adapter, RANK, {"group_by": "franchise"})
    assert {group["franchise"] for group in result.data["groups"]} == {
        "Servpro",
        "Jersey Mike\u2019s Subs",
    }
    assert "6 of the loans that fit name no franchise" in result.data["note"]


async def test_ppp_shows_the_employees_a_company_reported(site, adapter) -> None:
    result = await call_adapter(adapter, PPP, {"state": "Wyoming", "company": "prairie diners"})
    first, second = result.data["loans"]
    assert first == {
        "program": "PPP",
        "borrower_name": "Prairie Diner LLC",
        "street": "1 Example St",
        "city": "Cheyenne",
        "state": "WY",
        "zip": "82001-1234",
        "employees_reported": 75,
        "loan_date": "2020-04-15",
        "loan_amount": 190000.5,
        "loan_amount_at_first": 200000,
        "amount_not_paid_out": 0,
        "forgiven_amount": 191000.25,
        "forgiven_date": "2021-02-28",
        "status": "Paid in Full",
        "status_date": "2021-03-01",
        "term_months": 24,
        "sba_guaranty_percent": 100,
        "naics_code": "722511",
        "franchise": None,
        "business_type": "Corporation",
        "business_age": "Existing or more than 2 years old",
        "is_nonprofit": None,
        "lender": "Example Bank",
        "lender_id": "1",
        "lender_street": None,
        "lender_city": None,
        "lender_state": None,
        "lender_zip": None,
        "first_lender": "Sample Fintech",
        "first_lender_id": None,
        "first_lender_city": None,
        "first_lender_state": None,
        "project_city": None,
        "project_county": "LARAMIE",
        "project_state": "WY",
        "project_zip": None,
        "congressional_district": "WY-00",
        "rural_or_urban": "rural",
        "in_hubzone": False,
        "in_low_income_area": True,
        "loan_number": "1000000003",
        "sba_office_code": "0100",
        "draw": "first",
        "use_of_loan": {"payroll": 190000.5, "utilities": 1},
        "as_of": "2024-09-30",
    }
    assert (second["draw"], second["loan_date"], second["status"]) == (
        "second",
        "2021-02-01",
        "Not repaid or charged off",
    )
    assert second["forgiven_amount"] is None and second["status_date"] is None
    assert result.primitives[0].id == "sba-loans:PPP:1000000003"
    assert result.data["total_employees_reported"] == 136
    assert "under $150,000" in result.data["note"]
    assert result.source_urls == [f"https://data.sba.gov{path}" for path in (PPP_PAGE, PPP_FILE)]


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "AK"}, ["Northern Sample Inc", "Second Sample Inc"]),
        ({"state": "WY", "min_employees": 70}, ["Laramie Helpers", "Prairie Diner LLC"]),
        ({"state": "WY", "max_employees": 70}, ["Prairie Diner LLC"]),
        ({"state": "WY", "city": "laramie"}, ["Laramie Helpers"]),
        ({"state": "WY", "zip": "82070"}, ["Laramie Helpers"]),
        ({"state": "WY", "industry": "trucking"}, ["Zelda Quibble"]),
        ({"state": "WY", "naics": "4841"}, ["Zelda Quibble"]),
        ({"state": "WY", "min_amount": 1000000}, ["Laramie Helpers"]),
        ({"state": "AK", "lender": "sample fintech"}, ["Northern Sample Inc", "Second Sample Inc"]),
        ({"state": "GU"}, []),
    ],
)  # fmt: skip
async def test_ppp_filters(adapter, options, expected) -> None:
    assert await names(adapter, PPP, **options) == expected


async def test_ppp_labels_personal_facts_and_mends_the_broken_byte(adapter) -> None:
    result = await call_adapter(adapter, PPP, {"state": "WY", "sort": "newest"})
    loans = {loan["borrower_name"]: loan for loan in result.data["loans"]}
    assert result.data["loans"][0]["loan_date"] == "2021-02-01"
    person = loans["Zelda Quibble"]
    assert person["borrower_label"].startswith("This may be one person.")
    assert person["owner_answers"] == {
        "gender": "Female Owned",
        "veteran": "Veteran",
        "label": "The owners' own answers about themselves. This is personal.",
    }
    assert person["employees_reported"] is None
    helpers = loans["Laramie Helpers"]
    assert helpers["business_type"] == "501(c)3 - Non Profit" and helpers["is_nonprofit"] is True
    assert "owner_answers" not in helpers


async def test_ppp_needs_a_code_for_an_unknown_kind_of_business(adapter) -> None:
    with pytest.raises(InvalidOptions, match="Set naics"):
        await names(adapter, PPP, state="WY", industry="zorbing")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"state": "Narnia"}),
        (SEARCH, {"city": "Austin, TX", "state": "OK"}),
        (SEARCH, {"zip": "78"}),
        (SEARCH, {"naics": "7"}),
        (SEARCH, {"approved_from": "2026-02-01", "approved_to": "2026-01-01"}),
        (SEARCH, {"min_amount": 5, "max_amount": 4}),
        (SEARCH, {"min_jobs": 5, "max_jobs": 4}),
        (SEARCH, {"limit": 101}),
        (SEARCH, {"brand": "Servpro"}),
        (RANK, {"group_by": "first_mortgage_bank", "program": "7a"}),
        (RANK, {"group_by": "owner"}),
        (PPP, {"city": "Cheyenne"}),
        (PPP, {"state": "WY", "min_employees": 5, "max_employees": 4}),
    ],
)
async def test_invalid_options(site, adapter, capability, options) -> None:
    with pytest.raises(ValidationError):
        await call_adapter(adapter, capability, options)
    assert site.asked == []


async def test_a_name_without_letters_is_refused(adapter) -> None:
    with pytest.raises(InvalidOptions, match="letter or number"):
        await names(adapter, company="--")


async def test_a_file_replaced_during_the_read_is_refused_once(site, adapter) -> None:
    site.etags = ['"one"', '"two"', '"three"', '"four"']
    with pytest.raises(UpstreamError, match="replaced a loan file"):
        await names(adapter, program="7a")
    site.etags = []
    assert await names(adapter, program="504") == ["Hilltop Inn LP"]
    assert len(await names(adapter, program="7a")) == 7


async def test_changes_at_the_publisher_are_reported(site, adapter) -> None:
    good = dict(site.files)
    text = good[NEW_7A]
    broken = {
        "no longer has these columns.*BorrName": {NEW_7A: text.replace(b"BorrName,", b"Borrower,")},
        "changed the layout": {NEW_7A: text.replace(b'"', b"")},
        "layout or order": {NEW_7A: as_csv(COLUMNS_7A, NEW_LOANS[::-1])},
        "no longer lists the 7": {LOAN_PAGE: page(NEW_7A)},
        "lists no file after 2009-09-30": {
            LOAN_PAGE: page(NEW_504, NEW_7A, f"{FOLDER}FOIA_7a_FY2000_FY2009_asof_260930.csv")
        },
    }
    for message, files in broken.items():
        site.files = good | files
        adapter.memory, adapter.blocks = sba_loans.Memory(), sba_loans.Memory()
        with pytest.raises(UpstreamError, match=message):
            await names(adapter, approved_from="2020-01-01")
    site.files = good | {PPP_PAGE: page(NEW_7A)}
    with pytest.raises(UpstreamError, match="no longer lists the file of loans"):
        await names(adapter, PPP, state="WY")


def shops(*codes: str) -> list[dict[str, str]]:
    """One loan for each industry code, named after the code."""
    return [loan_7a("2026-01-01", f"Shop {c} LLC", NaicsCode=c, NaicsDescription="") for c in codes]


@pytest.mark.parametrize(
    ("typed", "right", "wrong"),
    [
        ("gas stations", "447110 447190 457110 457120", "457210 454310"),
        ("liquor stores", "445310 445320", "445298 424820"),
        ("clothing stores", "448110 448140 458110", "315250 424350 458210"),
        ("women's clothing stores", "448120 458110", "448110 315250"),
        ("clothing retailers", "448140 458110", "315250"),
        ("jewelry stores", "448310 458310", "339910"),
        ("software companies", "511210 513210 541511", "513110"),
        ("bookstores", "451211 459210", "323117 513130"),
        ("convenience stores", "445120 445131 447110 457110", "445110 445132"),
        ("restaurants", "722110 722211 722511 722513", "722410"),
        ("retail", "441110 449110 459999", "311811 423110 460000"),
        ("retail stores", "441110 459110", "311811"),
        ("transportation", "484121 492110", "532120 478000"),
        ("manufacturing", "311811 321999 332710", "300000 340000"),
        ("farms", "111998 112111", "113310 424910"),
        ("bathroom tile installation", "238340", "238350"),
    ],
)
async def test_everyday_words_find_old_and_new_industry_codes(
    site, adapter, typed, right, wrong
) -> None:
    site.files[NEW_7A] = as_csv(COLUMNS_7A, shops(*right.split(), *wrong.split()))
    found = await names(adapter, program="7a", industry=typed)
    assert sorted(found) == [f"Shop {code} LLC" for code in right.split()]
    ppp = [
        loan_ppp("WY", loan["BorrName"], NAICSCode=loan["NaicsCode"])
        for loan in shops(*right.split(), *wrong.split())
    ]
    site.files[PPP_FILE] = as_csv(COLUMNS_PPP, ppp, quote=False)
    found = await names(adapter, PPP, state="WY", industry=typed)
    assert sorted(found) == [f"Shop {code} LLC" for code in right.split()]


async def test_a_known_word_does_not_match_other_industry_names(site, adapter) -> None:
    row = loan_7a("2026-01-01", "Cable Maker LLC", NaicsCode="335921",
                  NaicsDescription="Fiber Optic Cable Manufacturing")  # fmt: skip
    site.files[NEW_7A] = as_csv(COLUMNS_7A, [row])
    assert await names(adapter, program="7a", industry="cable company") == []
    assert await names(adapter, program="7a", industry="fiber optics") == ["Cable Maker LLC"]


async def test_online_shops_and_old_codes_come_with_a_warning(adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"industry": "online store"})
    assert "Since October 2022 an online shop has the code of what it sells" in result.data["note"]
    result = await call_adapter(adapter, SEARCH, {"naics": "457110"})
    assert "loans can have 447110 in place of 457110." in result.data["note"]
    result = await call_adapter(adapter, SEARCH, {"naics": "238160"})
    assert "Industry codes change" not in result.data["note"]


LENDER_NAMES = (
    "Manufacturers and Traders Trust Company",
    "S & T Bank",
    "T Bank, National Association",
    "Live Oak Banking Company",
    "Zions Bancorporation, National Association",
    "Bank of the West",
    "East West Bank",
    "Community West Bank",
    "Citizens Bank of West Virginia, Inc",
    "Bank of America, National Association",
    "Woori America Bank",
    "Shinhan Bank America",
    "Fifth Third Bank",
    "The Huntington National Bank",
    "KeyBank National Association",
    "Mountain America FCU",
    "Example Federal Credit Union",
    "U.S. Bank, National Association",
    "US Metro Bank",
    "First Sample North Bank",
    "North Sample First Bank",
)


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("M&T Bank", ["Manufacturers and Traders Trust Company", "M&amp;T Bank Corporation"]),
        ("M and T Bank", ["Manufacturers and Traders Trust Company", "M&amp;T Bank Corporation"]),
        ("MT Bank", ["Manufacturers and Traders Trust Company", "M&amp;T Bank Corporation"]),
        ("T Bank", ["T Bank, National Association"]),
        ("BofA", ["Bank of America, National Association"]),
        ("Bank of America NA", ["Bank of America, National Association"]),
        ("5/3 Bank", ["Fifth Third Bank"]),
        ("Live Oak Bank", ["Live Oak Banking Company"]),
        ("Zions Bank", ["Zions Bancorporation, National Association"]),
        ("Bank of the West", ["Bank of the West"]),
        ("Bank of West", ["Bank of the West", "Citizens Bank of West Virginia, Inc"]),
        ("First North Bank", ["First Sample North Bank"]),
        ("Huntington Bank", ["The Huntington National Bank"]),
        ("the huntington", ["The Huntington National Bank"]),
        ("Key Bank", ["KeyBank National Association"]),
        ("US Bank", ["U.S. Bank, National Association"]),
        ("Mountain America Credit Union", ["Mountain America FCU"]),
        ("Example Credit Union", ["Example Federal Credit Union"]),
    ],
)
async def test_a_bank_is_found_by_its_everyday_name_and_alone(
    site, adapter, typed, expected
) -> None:
    rows = [loan_7a("2026-01-01", name, BankName=name) for name in LENDER_NAMES]
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    beside = "M&amp;T Bank Corporation"
    site.files[NEW_504] = as_csv(
        COLUMNS_504, [loan_504("2026-01-02", beside, ThirdPartyLender_Name=beside)]
    )
    found = await names(adapter, lender=typed)
    assert sorted(found) == sorted(name.replace("&amp;", "&") for name in expected)


async def test_a_brand_with_an_extra_word_is_still_found(site, adapter) -> None:
    result = await call_adapter(adapter, SEARCH, {"franchise": "Servpro Cleaning"})
    assert [loan["franchise"] for loan in result.data["loans"]] == ["Servpro"]
    assert "No loan names the brand Servpro Cleaning, so Servpro was used." in result.data["note"]
    ranked = await call_adapter(adapter, RANK, {"franchise": "Servpro Cleaning"})
    assert ranked.data["loans_that_fit"] == 1
    # A brand of its own is not swapped for a shorter one, but the answer says what it left out.
    brands = ("Sample Inn Express", "Sample Inn")
    rows = [loan_7a("2026-01-01", f"{b} LLC", FranchiseName=b) for b in brands]
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    adapter.memory, adapter.blocks = sba_loans.Memory(), sba_loans.Memory()
    result = await call_adapter(
        adapter, SEARCH, {"franchise": "sample inn express", "program": "7a"}
    )
    assert result.data["total"] == 1
    assert "Loans marked Sample Inn are not counted." in result.data["note"]


async def test_an_empty_answer_offers_the_shorter_published_name(site, adapter) -> None:
    site.files[NEW_7A] = as_csv(COLUMNS_7A, [loan_7a("2026-01-01", "A LLC", BankName="Zorbank")])
    result = await call_adapter(adapter, SEARCH, {"lender": "Zorbank Direct", "program": "7a"})
    assert result.data["total"] == 0 and "close: Zorbank." in result.data["note"]


@pytest.mark.parametrize(
    ("typed", "count"),
    [
        ("El Zorbo Restaurant", 1),
        ("Zorbo Restaurant", 1),
        ("El Restaurant", 0),
        ("St Quux Dental", 1),
        ("Saint Quux Dental", 1),
        ("Big Q Tires", 1),
        ("Big Q", 0),
    ],
)
async def test_a_short_word_stays_beside_the_next_one(site, adapter, typed, count) -> None:
    borrowers = ("EL ZORBO MEXICAN RESTAURANT LLC", "St. Quux Family Dental", "Big Sample Q Tires")
    site.files[NEW_7A] = as_csv(COLUMNS_7A, [loan_7a("2026-01-01", name) for name in borrowers])
    assert len(await names(adapter, program="7a", company=typed)) == count


async def test_banks_beside_504_loans_are_ranked_by_their_own_dollars(site, adapter) -> None:
    banks = [("Alpha Sample Bank", "9000000", "100000"), ("Beta Sample Bank", "200000", "5000000"),
             ("ALPHA SAMPLE BANK, N.A.", "1000000", "100000")]  # fmt: skip
    site.files[NEW_504] = as_csv(
        COLUMNS_504,
        [
            loan_504("2026-01-01", f"{bank} LLC", ThirdPartyLender_Name=bank, ThirdPartyDollars=own,
                     GrossApproval=sba)
            for bank, own, sba in banks
        ],
    )  # fmt: skip
    options = {"group_by": "first_mortgage_bank", "sort": "amount"}
    data = (await call_adapter(adapter, RANK, options)).data
    assert [
        (g["total_amount"], g["average_amount"], g["sba_504_amount"]) for g in data["groups"]
    ] == [
        (10_000_000, 5_000_000, 200_000),
        (200_000, 200_000, 5_000_000),
    ]
    assert (data["total_amount"], data["sba_504_amount"]) == (10_200_000, 5_200_000)


async def test_a_lender_with_both_kinds_of_loan_shows_both(site, adapter) -> None:
    both = "Sample Development Company"
    site.files[NEW_7A] = as_csv(
        COLUMNS_7A,
        [loan_7a("2026-01-01", f"{n} LLC", BankName=both, BankCity="Waco") for n in range(2)],
    )
    group = (await call_adapter(adapter, RANK, {})).data["groups"][0]
    assert group["loans_by_program"] == {"504": 1, "7(a)": 2} and "program" not in group
    # The newest loan is a 504 loan, and those files have no FDIC number.
    assert group["newest_approval_date"] == "2026-04-04"
    assert group["lender_fdic_number"] == "00001"


async def test_percent_codes_and_web_codes_are_read(site, adapter) -> None:
    site.files[PPP_FILE] = as_csv(
        COLUMNS_PPP,
        [
            loan_ppp("WY", "Q %26 Q PLASTICS INC."),
            loan_ppp("WY", "O%27ZORB KITCHEN, INC."),
            loan_ppp("WY", "R %26AMP%3B R LLC"),
        ],
        quote=False,
    )
    assert await names(adapter, PPP, state="WY", company="Q & Q Plastics") == [
        "Q & Q PLASTICS INC."
    ]
    assert await names(adapter, PPP, state="WY", company="Ozorb") == ["O'ZORB KITCHEN, INC."]
    assert await names(adapter, PPP, state="WY", company="R and R") == ["R & R LLC"]
    site.files[NEW_7A] = as_csv(
        COLUMNS_7A,
        [
            loan_7a("2026-01-01", f"{n} LLC", BorrCity=city, ProjectCounty=city)
            for n, city in enumerate(("O'Zorb", "O&#39;Zorb", "O&apos;Zorb", "Ozark"))
        ],
    )
    for place in ("city", "county"):
        assert len(await names(adapter, program="7a", **{place: "O'Zorb"})) == 3


async def test_paging_stops_where_offset_ends(adapter, monkeypatch) -> None:
    monkeypatch.setattr(sba_loans, "_MAX_OFFSET", 2)
    for capability in (SEARCH, RANK):
        result = await call_adapter(adapter, capability, {"limit": 2})
        assert result.page.next_cursor == "2"
        result = await call_adapter(adapter, capability, {"limit": 1, "offset": 2})
        assert result.page.next_cursor is None
        assert "Rows after 3 cannot be paged to." in result.data["note"]
    last = await call_adapter(adapter, RANK, {"limit": 2, "offset": 2})
    assert last.page.next_cursor is None and "cannot be paged" not in last.data["note"]


async def test_a_long_list_of_matched_names_is_counted(site, adapter) -> None:
    rows = [loan_7a("2026-01-01", f"{n} LLC", BankName=f"Sample Bank {n}") for n in range(13)]
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    result = await call_adapter(adapter, SEARCH, {"lender": "Sample Bank", "program": "7a"})
    assert len(result.data["names_matched"]["lender"]) == 10
    assert "3 more lender names matched." in result.data["note"]


@pytest.mark.parametrize("extra", [{}, {"company": "Pinyon Tacos"}])
async def test_a_period_before_the_files_gives_no_period(adapter, extra) -> None:
    result = await call_adapter(adapter, SEARCH, {"approved_to": "1985-01-01", **extra})
    assert result.data["total"] == 0 and "period" not in result.data
    assert "The files start at 2009-10-01" in result.data["note"]
    assert "Set approved_from" not in result.data["note"]


@pytest.mark.parametrize(
    ("options", "borrower"),
    [
        ({"city": "NYC"}, {"BorrCity": "New York", "BorrState": "NY"}),
        ({"city": "LA"}, {"BorrCity": "LOS ANGELES", "BorrState": "CA"}),
        ({"city": "SF"}, {"BorrCity": "San Francisco", "BorrState": "CA"}),
        ({"city": "Washington, DC"}, {"BorrCity": "WASHINGTON", "BorrState": "DC"}),
        ({"city": "DC"}, {"BorrCity": "WASHINGTON", "BorrState": "DC"}),
        ({"county": "Orleans Parish, LA"}, {"BorrState": "LA", "ProjectCounty": "ORLEANS"}),
        ({"business_age": "existing"}, {"BusinessAge": "Less than 4 years old but at least 3"}),
    ],
)
async def test_short_forms_and_rare_values(site, adapter, options, borrower) -> None:
    other = {"BorrCity": "Elsewhere", "ProjectCounty": "OTHER", "BusinessAge": "Unanswered"}
    rows = [
        loan_504("2026-01-01", "Right LLC", **borrower),
        loan_504("2026-01-02", "Wrong LLC", **other),
    ]
    site.files[NEW_504] = as_csv(COLUMNS_504, rows)
    assert await names(adapter, program="504", **options) == ["Right LLC"]


async def test_a_server_without_ranges_or_pages_is_reported(site, adapter) -> None:
    site.ranges = False
    with pytest.raises(UpstreamError, match="stopped serving parts"):
        await names(adapter)
    site.files = {}
    adapter.memory = sba_loans.Memory()
    with pytest.raises(PergamonError):
        await names(adapter)


def test_descriptor(settings: Settings) -> None:
    adapter = build_adapters(settings, HttpGateway(settings))[0]
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
    assert "Government Works" in (adapter.descriptor.license or "")


@pytest.mark.parametrize(
    ("column", "options"),
    [("LoanStatus", {"status": "charged_off"}), ("BusinessAge", {"business_age": "startup"})],
)
@pytest.mark.parametrize("capability", [SEARCH, RANK])
async def test_changed_labels_are_not_an_empty_answer(
    site, adapter, capability, column, options
) -> None:
    ranked = {"group_by": "state"} if capability == RANK else {}
    rows = [loan | {column: "CODE 7"} for loan in NEW_LOANS]
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    with pytest.raises(UpstreamError, match="CODE 7"):
        await call_adapter(adapter, capability, {"program": "7a", **options, **ranked})


async def test_a_label_that_no_loan_has_is_an_empty_answer(site, adapter) -> None:
    site.files[NEW_7A] = as_csv(COLUMNS_7A, [loan | {"LoanStatus": "PIF"} for loan in NEW_LOANS])
    result = await call_adapter(adapter, SEARCH, {"program": "7a", "status": "charged_off"})
    assert result.data["loans"] == [] and "No loan fits." in result.data["note"]


async def test_a_borrower_is_found_with_short_and_long_forms(adapter) -> None:
    assert await names(adapter, company="O'Zorb Roofing Co.") == ["O'Zorb Roofing Company"]
    assert (
        await names(adapter, company="J. & J. Sample Fuel Corporation")
        == ["J & J Sample Fuel Corp."] * 2
    )


async def test_a_loan_without_an_amount_is_not_a_loan_of_zero(site, adapter) -> None:
    rows = [loan_7a("2026-05-05", "Quillwort Bakery LLC", GrossApproval="")]
    site.files[NEW_7A] = as_csv(COLUMNS_7A, rows)
    result = await call_adapter(adapter, SEARCH, {"company": "Quillwort Bakery", "limit": 1})
    (loan,), (record,) = result.data["loans"], result.primitives
    assert (loan["borrower_name"], loan["loan_amount"]) == ("Quillwort Bakery LLC", None)
    assert record.amount is None and record.title == "Quillwort Bakery LLC, 7(a) loan"
