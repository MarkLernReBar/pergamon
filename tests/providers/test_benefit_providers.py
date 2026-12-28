from __future__ import annotations

import asyncio
import csv
import io
import re
import zipfile
from collections import Counter
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, PergamonError, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import benefit_providers
from pergamon.providers.benefit_providers import build_adapters

PLANS, CLIENTS, RENEWALS = "plans.vendors", "vendors.clients", "renewals.search"
FILE = re.compile(r"/FOIA%20Files/(\d{4})/Latest/(\w+)_\1_Latest\.zip")

ADDRESS = "US_ADDRESS1 US_ADDRESS2 US_CITY US_STATE US_ZIP FOREIGN_CNTRY"


def _columns(text: str, *addresses: str) -> list[str]:
    more = [f"{prefix}_{part}" for prefix in addresses for part in ADDRESS.split()]
    return ["ACK_ID", *text.split(), *more]


BENEFITS = "HEALTH DENTAL VISION LIFE_INSUR TEMP_DISAB LONG_TERM_DISAB UNEMP DRUG STOP_LOSS HMO PPO"
COLUMNS = {
    "F_5500": _columns(
        "FORM_PLAN_YEAR_BEGIN_DATE FORM_TAX_PRD TYPE_PLAN_ENTITY_CD FINAL_FILING_IND PLAN_NAME "
        "SPONS_DFE_PN PLAN_EFF_DATE SPONSOR_DFE_NAME SPONS_DFE_DBA_NAME SPONS_DFE_CARE_OF_NAME "
        "SPONS_DFE_EIN SPONS_DFE_PHONE_NUM BUSINESS_CODE ADMIN_NAME ADMIN_SIGNED_NAME "
        "SPONS_SIGNED_NAME SPONS_MANUAL_SIGNED_NAME TOT_PARTCP_BOY_CNT TOT_ACTIVE_PARTCP_CNT "
        "TYPE_PENSION_BNFT_CODE TYPE_WELFARE_BNFT_CODE COLLECTIVE_BARGAIN_IND SCH_C_ATTACHED_IND "
        "DATE_RECEIVED SUBTL_ACT_RTD_SEP_CNT TOT_ACT_RTD_SEP_BENEF_CNT INITIAL_FILING_IND "
        "BENEFIT_INSURANCE_IND BENEFIT_TRUST_IND BENEFIT_GEN_ASSET_IND",
        "SPONS_DFE_MAIL",
        "SPONS_DFE_LOC",
        "ADMIN",
    ),
    "F_SCH_A": _columns(
        "FORM_ID INS_CARRIER_NAME INS_CARRIER_EIN INS_CARRIER_NAIC_CODE INS_CONTRACT_NUM "
        "INS_PRSN_COVERED_EOY_CNT INS_POLICY_FROM_DATE INS_POLICY_TO_DATE INS_BROKER_COMM_TOT_AMT "
        "INS_BROKER_FEES_TOT_AMT PENSION_EOY_BAL_AMT "
        + " ".join(f"WLFR_BNFT_{name}_IND" for name in (*BENEFITS.split(), "INDEMNITY", "OTHER"))
        + " WLFR_TYPE_BNFT_OTH_TEXT WLFR_TOT_EARNED_PREM_AMT WLFR_TOT_CHARGES_PAID_AMT "
        "INS_FAIL_PROVIDE_INFO_IND INS_FAIL_PROVIDE_INFO_TEXT"
    ),
    "F_SCH_A_PART1": _columns(
        "FORM_ID ROW_ORDER INS_BROKER_NAME INS_BROKER_COMM_PD_AMT INS_BROKER_FEES_PD_AMT "
        "INS_BROKER_FEES_PD_TEXT INS_BROKER_CODE",
        "INS_BROKER",
    ),
    "F_SCH_C_PART1_ITEM1": _columns(
        "ROW_ORDER PROVIDER_ELIGIBLE_NAME PROVIDER_ELIGIBLE_EIN", "PROVIDER_ELIGIBLE"
    ),
    "F_SCH_C_PART1_ITEM2": _columns(
        "ROW_ORDER PROVIDER_OTHER_NAME PROVIDER_OTHER_EIN PROVIDER_OTHER_RELATION "
        "PROVIDER_OTHER_DIRECT_COMP_AMT PROV_OTHER_INDIRECT_COMP_IND PROV_OTHER_TOT_IND_COMP_AMT",
        "PROVIDER_OTHER",
    ),
    "F_SCH_C_PART1_ITEM2_CODES": _columns("ROW_ORDER CODE_ORDER SERVICE_CODE"),
    "F_SCH_C_PART1_ITEM3": _columns(
        "ROW_ORDER PROVIDER_INDIRECT_NAME PROVIDER_INDIRECT_COMP_AMT PROVIDER_PAYOR_NAME "
        "PROVIDER_PAYOR_EIN PROVIDER_COMP_EXPLAIN_TEXT",
        "PROVIDER_PAYOR",
    ),
    "F_SCH_C_PART1_ITEM3_CODES": _columns("ROW_ORDER CODE_ORDER SERVICE_CODE"),
    "F_SCH_C_PART2": _columns(
        "ROW_ORDER PROVIDER_FAIL_NAME PROVIDER_FAIL_EIN PROVIDER_FAIL_SRVC_CODE "
        "PROVIDER_FAIL_INFO_TEXT",
        "PROVIDER_FAIL",
    ),
    "F_SCH_C_PART3": _columns(
        "ROW_ORDER PROVIDER_TERM_NAME PROVIDER_TERM_EIN PROVIDER_TERM_POSITION "
        "PROVIDER_TERM_PHONE_NUM PROVIDER_TERM_TEXT",
        "PROVIDER_TERM",
    ),
    "F_SCH_H": _columns(
        "TOT_ASSETS_EOY_AMT TOT_CONTRIB_AMT ACCTNT_OPINION_TYPE_CD ACCOUNTANT_FIRM_NAME "
        "ACCOUNTANT_FIRM_EIN IQPA_AUDIT_FEES_AMT"
    ),
}


def _filing(number: int, year: int = 2025) -> str:
    return f"{year + 1}0731{number:06d}NAL0000000{number:05d}"[:30].ljust(30, "0")


class Files:
    """Made-up Form 5500 files of one year, with the columns that the real files have."""

    def __init__(self, year: int = 2025) -> None:
        self.year = year
        self.rows: dict[str, list[dict[str, str]]] = {name: [] for name in COLUMNS}

    def add(self, table: str, filing: str, **values: str) -> None:
        assert set(COLUMNS[table]) >= values.keys()
        self.rows[table].append({"ACK_ID": filing, **values})

    def plan(self, number: int, employer: str, **values: str) -> str:
        filing = _filing(number, self.year)
        defaults = {
            "FORM_PLAN_YEAR_BEGIN_DATE": f"{self.year}-01-01",
            "FORM_TAX_PRD": f"{self.year}-12-31",
            "TYPE_PLAN_ENTITY_CD": "2",
            "PLAN_NAME": f"{employer} PLAN",
            "SPONS_DFE_PN": "501",
            "SPONS_DFE_EIN": f"0{number:08d}",
            "SPONS_DFE_PHONE_NUM": "5125550100",
            "BUSINESS_CODE": "236200",
            "TOT_ACTIVE_PARTCP_CNT": "150",
            "SPONS_DFE_MAIL_US_ADDRESS1": "1 EXAMPLE ST",
            "SPONS_DFE_MAIL_US_CITY": "AUSTIN",
            "SPONS_DFE_MAIL_US_STATE": "TX",
            "SPONS_DFE_MAIL_US_ZIP": "787010001",
            "DATE_RECEIVED": f"{self.year + 1}-07-31",
        }
        self.add("F_5500", filing, **{**defaults, "SPONSOR_DFE_NAME": employer, **values})
        return filing

    def policy(self, filing: str, form: str, insurer: str, *kinds: str, **values: str) -> None:
        ticks = {f"WLFR_BNFT_{kind}_IND": "1" for kind in kinds}
        end = {"INS_POLICY_TO_DATE": f"{self.year}-12-31"}
        self.add("F_SCH_A", filing, FORM_ID=form, INS_CARRIER_NAME=insurer, **end | ticks | values)

    def broker(self, filing: str, form: str, name: str, pay: str = "", fees: str = "") -> None:
        self.add(
            "F_SCH_A_PART1",
            filing,
            FORM_ID=form,
            INS_BROKER_NAME=name,
            INS_BROKER_COMM_PD_AMT=pay,
            INS_BROKER_FEES_PD_AMT=fees,
            INS_BROKER_CODE="3",
            INS_BROKER_US_ADDRESS1="9 BROKER WAY",
            INS_BROKER_US_CITY="DALLAS",
            INS_BROKER_US_STATE="TX",
            INS_BROKER_US_ZIP="75201",
        )

    def paid(self, filing: str, order: str, name: str, codes: str, pay: str = "", **v: str) -> None:
        self.add(
            "F_SCH_C_PART1_ITEM2",
            filing,
            ROW_ORDER=order,
            PROVIDER_OTHER_NAME=name,
            PROVIDER_OTHER_DIRECT_COMP_AMT=pay,
            **v,
        )
        for number, code in enumerate(codes.split()):
            self.add(
                "F_SCH_C_PART1_ITEM2_CODES",
                filing,
                ROW_ORDER=order,
                CODE_ORDER=str(number),
                SERVICE_CODE=code,
            )

    def zip(self, table: str) -> bytes:
        out = io.StringIO()
        out.write(",".join(COLUMNS[table]) + "\r\n")
        writer = csv.DictWriter(out, COLUMNS[table], "", quoting=csv.QUOTE_ALL)
        writer.writerows(self.rows[table])
        held = io.BytesIO()
        with zipfile.ZipFile(held, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"{table}_{self.year}_layout.txt", "columns")
            archive.writestr(f"{table}_{self.year}_latest.csv", out.getvalue())
        return held.getvalue()


def example_files() -> Files:
    files = Files()
    acme = files.plan(
        1,
        "ACME BUILDERS, INC.",
        SPONS_DFE_EIN="010000001",
        TYPE_WELFARE_BNFT_CODE="4A4D",
        ADMIN_SIGNED_NAME="JO SAMPLE",
        SPONS_MANUAL_SIGNED_NAME="LEE SAMPLE",
        SPONS_DFE_CARE_OF_NAME="JO SAMPLE",
        COLLECTIVE_BARGAIN_IND="2",
        SCH_C_ATTACHED_IND="0",
        SUBTL_ACT_RTD_SEP_CNT="160",
        TOT_ACT_RTD_SEP_BENEF_CNT="165",
        INITIAL_FILING_IND="1",
        BENEFIT_INSURANCE_IND="1",
        BENEFIT_GEN_ASSET_IND="1",
    )
    files.policy(
        acme,
        "11",
        "EXAMPLE HEALTH INSURANCE COMPANY",
        "HEALTH",
        "DRUG",
        INS_CARRIER_EIN="020000001",
        INS_CONTRACT_NUM="GRP 1",
        INS_PRSN_COVERED_EOY_CNT="140",
        INS_POLICY_FROM_DATE="2025-07-01",
        INS_POLICY_TO_DATE="2026-06-30",
        INS_BROKER_COMM_TOT_AMT="3000",
        WLFR_TOT_CHARGES_PAID_AMT="90000",
        WLFR_TOT_EARNED_PREM_AMT="90000",
    )
    files.policy(
        acme,
        "12",
        "SAMPLE DENTAL MUTUAL",
        "DENTAL",
        WLFR_TOT_CHARGES_PAID_AMT="4000",
        WLFR_TOT_EARNED_PREM_AMT="6000",
        INS_FAIL_PROVIDE_INFO_IND="1",
        INS_FAIL_PROVIDE_INFO_TEXT="NO COMMISSION FIGURES",
    )
    files.broker(acme, "11", "Bright Benefits & Ins. Services, LLC", "2000", "500")
    files.broker(acme, "11", "PAT SAMPLE", "1000")
    files.broker(acme, "12", "OTHER AGENCY LLC", "70")
    saving = files.plan(
        2,
        "ACME BUILDERS INC",
        SPONS_DFE_EIN="010000001",
        SPONS_DFE_PN="001",
        PLAN_NAME="ACME 401(K) PLAN",
        TYPE_PENSION_BNFT_CODE="2E2J",
        TOT_ACTIVE_PARTCP_CNT="400",
        SCH_C_ATTACHED_IND="1",
        SUBTL_ACT_RTD_SEP_CNT="410",
    )
    files.policy(saving, "21", "EXAMPLE ANNUITY COMPANY", PENSION_EOY_BAL_AMT="5000")
    files.paid(
        saving,
        "1",
        "NORTHWIND RETIREMENT PLAN SERVICES",
        "15 64 50",
        "12000",
        PROV_OTHER_TOT_IND_COMP_AMT="300",
        PROVIDER_OTHER_EIN="030000001",
        PROV_OTHER_INDIRECT_COMP_IND="1",
        PROVIDER_OTHER_US_CITY="BOSTON",
        PROVIDER_OTHER_US_STATE="MA",
    )
    files.paid(saving, "2", "HARBOR ADVISORS LLC", "27", "25000")
    files.paid(saving, "3", "KIM SAMPLE", "30", "60000")
    files.paid(saving, "4", "SAM SAMPLE", "49", "50000", PROVIDER_OTHER_RELATION="EMPLOYEE")
    files.add(
        "F_SCH_C_PART1_ITEM3",
        saving,
        ROW_ORDER="1",
        PROVIDER_INDIRECT_NAME="NORTHWIND RETIREMENT PLAN SERVICES",
        PROVIDER_INDIRECT_COMP_AMT="300",
        PROVIDER_PAYOR_NAME="EXAMPLE FUNDS",
        PROVIDER_PAYOR_US_CITY="RENO",
        PROVIDER_PAYOR_US_STATE="NV",
    )
    files.add("F_SCH_C_PART1_ITEM3_CODES", saving, ROW_ORDER="1", SERVICE_CODE="60")
    files.add("F_SCH_C_PART1_ITEM1", saving, PROVIDER_ELIGIBLE_NAME="EXAMPLE FUNDS")
    files.add(
        "F_SCH_C_PART2",
        saving,
        PROVIDER_FAIL_NAME="QUIET CAPITAL LLC",
        PROVIDER_FAIL_INFO_TEXT="NO REPLY",
    )
    files.add(
        "F_SCH_C_PART3",
        saving,
        PROVIDER_TERM_NAME="OLD AUDIT CPAS",
        PROVIDER_TERM_PHONE_NUM="5125550111",
        PROVIDER_TERM_TEXT="FEES",
    )
    files.add(
        "F_SCH_H",
        saving,
        ACCOUNTANT_FIRM_NAME="LEDGER & CO CPAS",
        ACCOUNTANT_FIRM_EIN="040000001",
        ACCTNT_OPINION_TYPE_CD="1",
        IQPA_AUDIT_FEES_AMT="9500",
        TOT_ASSETS_EOY_AMT="7000000",
        TOT_CONTRIB_AMT="0",
    )
    files.plan(3, "ACME BUILDERS SUPPLY CO", SPONS_DFE_MAIL_US_STATE="OK")

    # Clients of the same broker, each different in one thing.
    def client(number: int, name: str, **values: str) -> str:
        filing = files.plan(number, name, **values)
        files.policy(filing, "1", "SAMPLE DENTAL MUTUAL", "DENTAL")
        files.broker(filing, "1", "BRIGHT BENEFITS AND INSURANCE SVCS", "10")
        return filing

    client(4, "BIRCH TRUCKING LLC", BUSINESS_CODE="484120", TOT_ACTIVE_PARTCP_CNT="60")
    client(5, "CEDAR HOSPITAL", BUSINESS_CODE="622000", TOT_ACTIVE_PARTCP_CNT="2500")
    client(6, "DOGWOOD LLC", SPONS_DFE_MAIL_US_STATE="OK", SPONS_DFE_MAIL_US_CITY="TULSA")
    client(7, "ELM POOLED TRUST", TYPE_PLAN_ENTITY_CD="4")
    client(8, "FIR ENDED LLC", FINAL_FILING_IND="1", TOT_ACTIVE_PARTCP_CNT="")
    # A clinic whose row holds a line break and quotes.
    client(9, 'GUM "GRAND"\r\nCLINIC', BUSINESS_CODE="621100", TOT_ACTIVE_PARTCP_CNT="90")
    for number in range(100, 160):
        files.plan(number, f"FILLER {number} LLC", TOT_ACTIVE_PARTCP_CNT="1")
    # A name of exactly 35 letters was cut. The rows of one filing need not stay together.
    files.paid(saving, "5", "CONTOSO TRUST AND CUSTODY COMPANY O", "21", "7000")
    return files


def older_files() -> Files:
    """The year before, when no question asks for more."""
    files = Files(2024)
    files.plan(1, "UNRELATED LLC")
    return files


class Site:
    def __init__(self, *years: Files) -> None:
        self.years = {str(files.year): files for files in years}
        self.asked: list[str] = []
        self.change: Callable[[str, bytes], bytes | int] = lambda _, content: content

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "www.askebsa.dol.gov"
        found = FILE.fullmatch(request.url.raw_path.decode())
        assert found, request.url
        year, table = found.groups()
        self.asked.append(f"{table} {year}")
        if year not in self.years:
            return httpx.Response(404)
        content = self.change(table, self.years[year].zip(table))
        if isinstance(content, int):
            return httpx.Response(content)
        first, last = map(int, request.headers["range"].removeprefix("bytes=").split("-"))
        part = content[first : last + 1]
        spot = f"bytes {first}-{first + len(part) - 1}/{len(content)}"
        return httpx.Response(206, content=part, headers={"content-range": spot, "etag": "1"})


Ask = Callable[..., dict[str, Any]]


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fixed day, and pieces so small that a file can span several of them."""
    monkeypatch.setattr(benefit_providers, "_today", lambda: date(2026, 12, 1))
    monkeypatch.setattr(benefit_providers, "_PIECE", 900)
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


@pytest.fixture
def site() -> Site:
    return Site(example_files(), older_files())


@pytest.fixture
def adapter(settings: Settings, site: Site) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    return build_adapters(settings, http)[0]


@pytest.fixture
def ask(adapter: Any) -> Ask:
    def run(capability: str, **options: Any) -> dict[str, Any]:
        result = asyncio.run(call_adapter(adapter, capability, options))
        assert len(result.primitives) == result.data["count"]
        return dict(result.data)

    return run


def _names(data: dict[str, Any]) -> list[str]:
    return [plan["employer"] for plan in data["plans"]]


def test_a_company_shows_every_vendor_with_pay_and_renewal(ask: Ask) -> None:
    data = ask(PLANS, employer="Acme Builders")
    assert (data["plan_year"], data["total"]) == (2025, 2)
    saving, health = data["plans"]  # The plan with more people comes first.
    assert [saving["plan_number"], health["plan_number"]] == ["001", "501"]
    assert health["ein"] == "01-0000001"
    assert health["phone"] == "512-555-0100"
    assert health["address"] == "1 EXAMPLE ST, AUSTIN, TX 78701-0001"
    assert health["plan_types"] == ["health", "dental"]
    assert health["industry"] and health["plan_run_by"] == "single employer"
    assert health["union_plan"] is False
    # The total holds survivors too. The other filing gives only the part without them.
    assert (health["participants_at_end"], saving["participants_at_end"]) == (165, 410)
    assert health["benefits_paid_from"] == ["insurance", "the employer's own money"]
    assert health["first_filing"] is True and "first_filing" not in saving
    assert health["no_vendor_schedule"] and "no_vendor_schedule" not in saving
    medical, dental = health["insurance"]
    assert medical["insurer"] == "EXAMPLE HEALTH INSURANCE COMPANY"
    assert medical["benefits"] == ["health", "prescription_drug"]
    assert (medical["policy_end"], medical["renewal_month"]) == ("2026-06-30", "July")
    assert (medical["people_covered"], medical["premiums_paid"]) == (140, 90000)
    assert dental["renewal_month"] == "January"
    assert dental["insurer_withheld"] == "NO COMMISSION FIGURES"
    broker, person = medical["brokers"]
    assert (broker["commissions"], broker["fees"]) == (2000, 500)
    assert broker["address"] == "9 BROKER WAY, DALLAS, TX 75201"
    assert broker["type"] == "insurance agent or broker"
    assert "label" not in broker and "one person" in person["label"]
    assert [b["name"] for b in dental["brokers"]] == ["OTHER AGENCY LLC"]
    assert saving["insurance"][0]["benefits"] == ["retirement contract"]
    assert [v["name"] for v in saving["paid_vendors"]] == [
        "HARBOR ADVISORS LLC",
        "NORTHWIND RETIREMENT PLAN SERVICES",
        "CONTOSO TRUST AND CUSTODY COMPANY O",
    ]
    keeper = saving["paid_vendors"][1]
    assert keeper["roles"] == ["recordkeeper"]
    assert keeper["services"][0] == "15 recordkeeping"
    assert (keeper["direct_pay"], keeper["indirect_pay"]) == (12000, 300)
    assert (keeper["gets_indirect_pay"], keeper["address"]) == (True, "BOSTON, MA")
    assert saving["indirect_payments"][0]["paid_by_address"] == "RENO, NV"
    assert saving["indirect_payments"][0]["services"] == ["60 sub-transfer agency fees"]
    assert saving["vendors_that_withheld_pay_details"] == [
        {"name": "QUIET CAPITAL LLC", "not_given": "NO REPLY"}
    ]
    assert saving["vendors_that_disclosed_indirect_pay_total"] == 1
    assert saving["replaced_auditors_and_actuaries"][0]["phone"] == "512-555-0111"
    assert saving["auditor"] == {
        "name": "LEDGER & CO CPAS",
        "ein": "04-0000001",
        "opinion": "unmodified",
    }
    assert saving["finances"] == {"plan_assets": 7000000, "audit_fees": 9500}


def test_the_summary_ranks_vendors_by_role(ask: Ask) -> None:
    vendors = ask(PLANS, employer="Acme Builders", rows_per_plan=1)["vendors"]
    paid = {role: [(v["name"], v["paid"]) for v in held] for role, held in vendors.items()}
    assert paid["broker"] == [
        ("Bright Benefits & Ins. Services, LLC", 2500),
        ("PAT SAMPLE", 1000),
        ("OTHER AGENCY LLC", 70),
    ]
    # The same amount twice is one premium. Two amounts are two parts of a contract.
    assert paid["insurer"][:2] == [
        ("EXAMPLE HEALTH INSURANCE COMPANY", 90000),
        ("SAMPLE DENTAL MUTUAL", 10000),
    ]
    assert paid["recordkeeper"] == [("NORTHWIND RETIREMENT PLAN SERVICES", 12300)]
    assert paid["investment_adviser"] == [("HARBOR ADVISORS LLC", 25000)]
    assert paid["auditor"] == [("LEDGER & CO CPAS", None)]
    assert vendors["recordkeeper"][0]["plan_numbers"] == ["001"]


def test_personal_names_are_labelled_and_paid_employees_left_out(ask: Ask) -> None:
    data = ask(PLANS, ein="01-0000001")
    health = data["plans"][1]
    assert (health["signed_for_plan"], health["signed_for_employer"]) == (
        "JO SAMPLE",
        "LEE SAMPLE",
    )
    assert "personal" in health["signer_label"] and "personal" in health["care_of_label"]
    assert "employer_label" not in health
    assert "KIM SAMPLE" not in str(data) and "SAM SAMPLE" not in str(data)
    assert "2 paid employees" in data["note"]


def test_long_lists_are_cut_and_say_so(ask: Ask) -> None:
    data = ask(PLANS, employer="Acme Builders", rows_per_plan=1)
    assert len(data["plans"][0]["paid_vendors"]) == 1
    assert data["plans"][0]["paid_vendors_total"] == 3
    assert "stop at 1 rows" in data["note"]
    assert "stop at" not in ask(PLANS, employer="Acme Builders")["note"]


@pytest.mark.parametrize(
    "typed",
    [
        "acme builders",
        "ACME Builders Incorporated",
        "Acme-Builder's Co.",
        "AcmeBuilders",
        "Acme Bldrs",
    ],
)
def test_an_employer_matches_however_it_is_spelled(ask: Ask, typed: str) -> None:
    data = ask(PLANS, employer=typed)
    assert data["total"] == 2
    assert "ACME BUILDERS SUPPLY CO" in data["note"]


def test_part_of_a_name_lists_the_employers_that_hold_it(ask: Ask) -> None:
    data = ask(PLANS, employer="Acme")
    assert data["total"] == 3
    assert "No employer is listed as exactly Acme" in data["note"]
    assert "2 employer tax numbers" in data["note"]
    assert _names(ask(PLANS, employer="supply acme", state="Oklahoma")) == [
        "ACME BUILDERS SUPPLY CO"
    ]


def test_an_unknown_company_says_which_years_were_read(ask: Ask) -> None:
    nobody = ask(PLANS, employer="Acmee Bilders")
    assert (nobody["plans"], nobody["plan_year"]) == ([], None)
    assert "Plan years 2025 and 2024 were read, with 69 and 1 filings." in nobody["note"]
    assert "None of them names Acmee Bilders." in nobody["note"]
    assert "close word: ACME, BUILDER" in nobody["note"]
    assert "5500-SF" in nobody["note"]


def test_plans_that_are_not_due_yet_come_from_the_year_before(site: Site, adapter: Any) -> None:
    before = site.years["2024"]
    july = {"FORM_PLAN_YEAR_BEGIN_DATE": "2024-07-01", "FORM_TAX_PRD": "2025-06-30"}
    acme = {"SPONS_DFE_EIN": "010000001"}
    vision = before.plan(2, "ACME BUILDERS INC", SPONS_DFE_PN="502", **july, **acme)
    before.policy(vision, "1", "SAMPLE VISION CO", "VISION", INS_POLICY_TO_DATE="2025-06-30")
    # This plan has filed for 2025 as well, so the older filing is not shown.
    before.plan(3, "ACME BUILDERS INC", SPONS_DFE_PN="501", **acme)
    before.plan(4, "OLDER LLC", FORM_PLAN_YEAR_BEGIN_DATE="2024-09-01")

    def run(capability: str = PLANS, **options: Any) -> Any:
        return asyncio.run(call_adapter(adapter, capability, options))

    found = run(employer="Acme Builders")
    held = [(p["plan_number"], p["plan_year"]) for p in found.data["plans"]]
    assert held == [("001", 2025), ("501", 2025), ("502", 2024)]
    assert [item.url[-25:] for item in found.primitives] == [
        "st/F_5500_2025_Latest.zip",
        "st/F_5500_2025_Latest.zip",
        "st/F_5500_2024_Latest.zip",
    ]
    assert "SAMPLE VISION CO" in [v["name"] for v in found.data["vendors"]["insurer"]]
    assert "Plans found only in the 2024 files: 1." in found.data["note"]
    assert "Plan years that start after January 2025 are mostly not due" in found.data["note"]
    older = run(employer="Older")
    assert (older.data["plan_year"], older.data["plans"][0]["plan_year_start"]) == (
        2024,
        "2024-09-01",
    )
    assert older.primitives[0].url.endswith("/2024/Latest/F_5500_2024_Latest.zip")
    assert "name no vendor" in older.data["note"]
    assert run(employer="Older", plan_year=2025).data["total"] == 0

    # Plans that renew in July are looked up in the year before, and January ones are not.
    for capability, more in ((RENEWALS, {}), (CLIENTS, {"vendor": "Sample Vision"})):
        data = run(capability, renewal_month=7, **more).data
        assert (data["plan_year"], _names(data)) == (2024, ["ACME BUILDERS INC"])
        assert "Set plan_year to 2025 for those that have filed" in data["note"]
    assert run(RENEWALS, renewal_month=7, plan_year=2025).data["plan_year"] == 2025
    assert run(RENEWALS, renewal_month=1).data["plan_year"] == 2025
    assert "Set plan_year to 2024 for those." in run(RENEWALS).data["note"]


def test_late_filings_for_older_years_are_left_out(site: Site, ask: Ask) -> None:
    files = site.years["2025"]
    for number, start in ((30, "2022-01-01"), (31, "2012-01-01"), (32, "2024-10-01"), (33, "")):
        filing = files.plan(
            number,
            "HAZEL LLC",
            SPONS_DFE_EIN="050000001",
            SPONS_DFE_PN=f"5{number}",
            FORM_PLAN_YEAR_BEGIN_DATE=start,
        )
        files.policy(filing, "1", "HAZEL HEALTH CO", "HEALTH", WLFR_TOT_CHARGES_PAID_AMT="100")
    data = ask(PLANS, employer="Hazel")
    # A year that began in October 2024 runs into 2025, so it is a current one.
    assert [plan["plan_number"] for plan in data["plans"]] == ["532", "533"]
    assert data["vendors"]["insurer"][0]["paid"] == 200
    assert "2 late filings for older plan years are left out." in data["note"]
    assert "are left out" not in ask(PLANS, employer="Birch Trucking")["note"]
    for capability, more in ((RENEWALS, {"benefit": "health"}), (CLIENTS, {"vendor": "Hazel"})):
        data = ask(capability, city="Austin", renewal_month=1, **more)
        assert _names(data).count("HAZEL LLC") == 2
        assert "2 late filings for older plan years are left out." in data["note"]


def test_part_of_a_name_counts_late_filings_too(site: Site, ask: Ask) -> None:
    files = site.years["2025"]
    files.plan(30, "HAZEL FARMS LLC")
    files.plan(31, "HAZEL FARMS LLC", FORM_PLAN_YEAR_BEGIN_DATE="2012-01-01")
    data = ask(PLANS, employer="Hazel")
    assert (data["total"], "1 late filings for older" in data["note"]) == (1, True)


def test_two_filings_of_one_plan_count_its_vendors_once(site: Site, ask: Ask) -> None:
    files = site.years["2025"]
    for number, start in ((30, "2025-01-01"), (31, "2026-01-01")):
        filing = files.plan(
            number,
            "HAZEL LLC",
            SPONS_DFE_EIN="050000001",
            FORM_PLAN_YEAR_BEGIN_DATE=start,
            TOT_ACTIVE_PARTCP_CNT=str(200 - number),
        )
        files.policy(filing, "1", "HAZEL CO", "HEALTH", WLFR_TOT_CHARGES_PAID_AMT=str(number))
    data = ask(PLANS, employer="Hazel")
    assert (data["total"], data["vendors"]["insurer"][0]["paid"]) == (2, 30)


def test_a_larger_employer_with_the_same_start_is_named_first(site: Site, ask: Ask) -> None:
    site.years["2025"].plan(
        30, "ACME BUILDERS OF AMERICA INC", SPONS_DFE_EIN="050000001", TOT_ACTIVE_PARTCP_CNT="9000"
    )
    data = ask(PLANS, employer="Acme Builders")
    assert data["total"] == 2
    assert data["larger_employers"] == [
        {"name": "ACME BUILDERS OF AMERICA INC", "ein": "05-0000001", "active_participants": 9000}
    ]
    assert data["note"].startswith("Larger employers start with this name")
    assert "EIN 05-0000001, 9,000 people" in data["note"]
    # The smaller supply company is only listed as another name.
    assert "larger_employers" not in ask(PLANS, employer="Acme Builders Supply")


@pytest.mark.parametrize(
    ("flag", "vendor", "says_none"),
    [("0", False, True), ("0", True, False), ("", False, False), ("1", False, False)],
)
def test_a_missing_vendor_schedule_is_only_said_when_the_filing_says_so(
    site: Site, ask: Ask, flag: str, vendor: bool, says_none: bool
) -> None:
    files = site.years["2025"]
    filing = files.plan(30, "HAZEL LLC", SCH_C_ATTACHED_IND=flag)
    if vendor:
        files.paid(filing, "1", "NORTHWIND LLC", "15", "10")
    assert ("no_vendor_schedule" in ask(PLANS, employer="Hazel")["plans"][0]) is says_none


def test_firms_marked_as_employees_stay_and_people_do_not(site: Site, ask: Ask) -> None:
    files = site.years["2025"]
    filing = files.plan(30, "HAZEL LLC", SCH_C_ATTACHED_IND="1")
    rows = {
        "NORTHWIND ANNUITY INSURANCE COMPANY": ("15 30", ""),
        "HARBOR ASSISTANCE CO": ("49", "EMPLOYEE ASSISTANCE"),
        "HZL": ("49", "EMPLOYEE ORG"),
        "HARBOR STAFFING INC": ("49", "EMPLOYEE"),
        "KIM SAMPLE": ("15 30", ""),
        "J.SAMPLE": ("49", "EMPLOYEE OF EMPLOYER"),
        "EMPLOYEE ID 12": ("30", "NONE"),
        "1481": ("30", "NONE"),
        "PENSION ANALYST 2": ("49", "EMPLOYEE"),
    }
    for number, (name, (codes, relation)) in enumerate(rows.items()):
        files.paid(filing, str(number), name, codes, "9", PROVIDER_OTHER_RELATION=relation)
    data = ask(PLANS, employer="Hazel")
    assert [v["name"] for v in data["plans"][0]["paid_vendors"]] == [*rows][:4]
    assert "5 paid employees" in data["note"]
    assert data["vendors"]["recordkeeper"][0]["name"] == "NORTHWIND ANNUITY INSURANCE COMPANY"
    assert _names(ask(CLIENTS, vendor="HZL")) == ["HAZEL LLC"]
    assert _names(ask(CLIENTS, vendor="Kim Sample")) == []


def test_clients_of_a_broker_with_its_pay(ask: Ask) -> None:
    data = ask(CLIENTS, vendor="Bright Benefits and Insurance Service", role="broker")
    # The largest plan comes first and the pooled trust is left out.
    assert _names(data) == [
        "CEDAR HOSPITAL",
        "ACME BUILDERS, INC.",
        "DOGWOOD LLC",
        'GUM "GRAND" CLINIC',
        "BIRCH TRUCKING LLC",
        "FIR ENDED LLC",
    ]
    assert (data["total"], data["employers"]) == (6, 6)
    assert data["plans_by_state"] == {"TX": 5, "OK": 1}
    assert data["names_matched"] == {
        "BRIGHT BENEFITS AND INSURANCE SVCS": 6,
        "Bright Benefits & Ins. Services, LLC": 1,
    }
    acme = data["plans"][1]
    assert (acme["vendor_commissions"], acme["vendor_fees"]) == (2000, 500)
    assert [p["insurer"] for p in acme["policies"]] == ["EXAMPLE HEALTH INSURANCE COMPANY"]
    assert data["plans"][-1]["plan_ended"] is True


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "Oklahoma"}, ["DOGWOOD LLC"]),
        ({"city": "tulsa, ok"}, ["DOGWOOD LLC"]),
        ({"min_people": 150, "max_people": 150}, ["ACME BUILDERS, INC.", "DOGWOOD LLC"]),
        ({"max_people": 0}, ["FIR ENDED LLC"]),
        ({"naics": "4841"}, ["BIRCH TRUCKING LLC"]),
        ({"naics": "484121"}, ["BIRCH TRUCKING LLC"]),
        ({"industry": "trucking"}, ["BIRCH TRUCKING LLC"]),
        # The files group 622110 under 622000 and 484121 under 484120.
        ({"naics": "622110"}, ["CEDAR HOSPITAL"]),
        ({"benefit": "health"}, ["ACME BUILDERS, INC."]),
        ({"renewal_month": 7}, ["ACME BUILDERS, INC."]),
        ({"renewal_month": 7, "benefit": "dental"}, []),
        ({"sort": "smallest", "limit": 1}, ["FIR ENDED LLC"]),
        ({"limit": 2, "offset": 4}, ["BIRCH TRUCKING LLC", "FIR ENDED LLC"]),
    ],
)
def test_clients_filters(ask: Ask, options: dict[str, Any], expected: list[str]) -> None:
    data = ask(CLIENTS, vendor="bright benefits", plan_year=2025, **options)
    assert _names(data) == expected


def test_wide_industry_words_say_which_codes_were_read(site: Site, ask: Ask) -> None:
    files = site.years["2025"]
    # 524140 is a code of Form 5500 for life and health insurers. NAICS has 524113 and 524114.
    codes = {"HAZEL HOMES LLC": "531310", "IVY MUTUAL": "524140", "JUNIPER AGENCY": "524210"}
    for number, (name, code) in enumerate(codes.items(), 30):
        files.policy(files.plan(number, name, BUSINESS_CODE=code), "1", "X CO", "HEALTH")
    homes = ask(RENEWALS, industry="Real estate companies")
    assert _names(homes) == ["HAZEL HOMES LLC"]
    assert "Real estate companies was read as NAICS 531. Set naics" in homes["note"]
    assert _names(ask(RENEWALS, industry="insurance")) == ["IVY MUTUAL", "JUNIPER AGENCY"]
    assert _names(ask(RENEWALS, naics="524114")) == ["IVY MUTUAL"]
    assert "trucking was read as NAICS 484" in ask(RENEWALS, industry="trucking")["note"]


def test_no_client_says_which_filter_left_none(ask: Ask) -> None:
    note = ask(CLIENTS, vendor="Bright Benefits", state="OK", min_people=5000)["note"]
    assert "No plan fits. 7 plans name Bright Benefits." in note
    assert "Of those, 1 fit state OK." in note
    assert "Of those, 0 fit 5,000 people or more." in note
    assert "offset is past the last of 6" in ask(CLIENTS, vendor="Bright", offset=50)["note"]


@pytest.mark.parametrize(
    ("vendor", "role", "found"),
    [
        ("Northwind Retirement", "recordkeeper", True),
        ("Northwind Retirement", "investment_adviser", False),
        ("Harbor Advisors", None, True),
        ("Harbor Advisers", "investment_adviser", True),
        ("Ledger & Company CPAs", "auditor", True),
        ("Ledger", "broker", False),
        ("Example Funds", None, True),
        ("Example Funds", "recordkeeper", False),
        ("Example Annuity", "insurer", True),
        # The file cut this name at 35 letters.
        ("Contoso Trust and Custody Company of Ohio", "custodian_or_trustee", True),
        ("Contoso Trust and Lending Company of Ohio", None, False),
        ("Kim Sample", None, False),
        ("Sam Sample", None, False),
    ],
)
def test_vendor_roles(ask: Ask, vendor: str, role: str | None, found: bool) -> None:
    data = ask(CLIENTS, vendor=vendor, role=role)
    assert _names(data) == (["ACME BUILDERS INC"] if found else [])


def test_what_the_vendor_does_is_shown(ask: Ask) -> None:
    keeper = ask(CLIENTS, vendor="Northwind")["plans"][0]
    assert [v["name"] for v in keeper["vendor_services"]] == ["NORTHWIND RETIREMENT PLAN SERVICES"]
    assert keeper["vendor_services"][0]["direct_pay"] == 12000
    assert ask(CLIENTS, vendor="Ledger")["plans"][0]["auditor"]["name"] == "LEDGER & CO CPAS"
    funds = ask(CLIENTS, vendor="Example Funds")["plans"][0]
    assert "only as a firm that disclosed" in funds["vendor_role"]
    note = ask(CLIENTS, vendor="Example Funds", role="recordkeeper")["note"]
    assert "1 more plan rows name it only as a firm that disclosed" in note


@pytest.mark.parametrize(
    ("typed", "published"),
    [
        ("Met Life", "METROPOLITAN LIFE INSURANCE COMPANY"),
        ("MetLife Insurance", "METROPOLITAN LIFE INSURANCE COMPANY"),
        ("BCBS of Texas", "BLUECROSS BLUESHIELD OF TEXAS"),
        ("Blue Cross and Blue Shield of Texas", "BCBS OF TEXAS"),
        ("Kaiser Permanente", "KAISER FOUNDATION HEALTH PLAN, INC."),
        ("Empower Retirement", "EMPOWER ANNUITY INSURANCE COMPANY OF AMERICA"),
        ("Principal Financial Group", "PRINCIPAL LIFE INSURANCE COMPANY"),
        ("The Lincoln Financial Group", "THE LINCOLN NATIONAL LIFE INSURANCE COMPANY"),
        ("Voya Financial, Inc.", "VOYA RETIREMENT INSURANCE AND ANNUITY COMPANY"),
        ("UnitedHealth Group", "UNITED HEALTHCARE INSURANCE COMPANY"),
        ("Cigna Healthcare", "CIGNA HEALTH AND LIFE INSURANCE COMPANY"),
    ],
)
def test_everyday_vendor_names_find_the_published_one(
    site: Site, ask: Ask, typed: str, published: str
) -> None:
    files = site.years["2025"]
    files.policy(files.plan(20, "HAZEL LLC"), "1", published, "DENTAL")
    files.policy(files.plan(21, "IVY LLC"), "1", "BLUE CROSS BLUE SHIELD OF OHIO", "DENTAL")
    assert _names(ask(CLIENTS, vendor=typed, role="insurer")) == ["HAZEL LLC"]


def test_a_shorter_vendor_name_that_finds_far_more_is_named(site: Site, ask: Ask) -> None:
    files = site.years["2025"]
    for number in range(20, 32):
        name = "ZEPHYR PENSION GROUP" if number == 20 else "ZEPHYR LIFE CO"
        files.policy(files.plan(number, f"HAZEL {number} LLC"), "1", name, "DENTAL")
    data = ask(CLIENTS, vendor="Zephyr Pension", role="insurer")
    assert data["total"] == 1
    assert "Zephyr alone matches 12 plans before other filters" in data["note"]
    assert "alone matches" not in ask(CLIENTS, vendor="Zephyr Life", role="insurer")["note"]
    # Words that many firms share are not worth a try on their own.
    assert "alone matches" not in ask(CLIENTS, vendor="Sample Dental")["note"]
    assert "alone matches" not in ask(CLIENTS, vendor="Life Pension")["note"]


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("PAT SAMPLE", True),
        ("SAMPLE, PAT Q", True),
        ("GRANT THORNTON", False),
        ("SAMPLE & SAMPLE", False),
        ("SAMPLE DENTAL", False),
        ("N/A", False),
    ],
)
def test_names_that_may_be_personal_are_labelled_everywhere(
    site: Site, ask: Ask, name: str, label: bool
) -> None:
    files = site.years["2025"]
    filing = files.plan(30, "HAZEL LLC")
    files.policy(filing, "1", "X CO", "DENTAL")
    files.broker(filing, "1", name, "5")
    data = ask(PLANS, employer="Hazel")
    broker = data["plans"][0]["insurance"][0]["brokers"][0]
    assert ("label" in broker, "label" in data["vendors"]["broker"][0]) == (label, label)


def test_renewals_in_a_month(ask: Ask) -> None:
    assert _names(ask(RENEWALS, renewal_month=7, plan_year=2025)) == ["ACME BUILDERS, INC."]
    # Retirement contracts, ended plans and pooled trusts do not renew.
    january = ask(RENEWALS, renewal_month=1, state="TX")
    assert _names(january) == [
        "CEDAR HOSPITAL",
        "ACME BUILDERS, INC.",
        'GUM "GRAND" CLINIC',
        "BIRCH TRUCKING LLC",
    ]
    policy = january["plans"][1]["policies"][0]
    assert (policy["insurer"], policy["brokers"][0]["name"]) == (
        "SAMPLE DENTAL MUTUAL",
        "OTHER AGENCY LLC",
    )
    assert "month after the reported policy year ends" in january["note"]


def test_the_newest_year_follows_the_filing_deadline(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    for day, year in ((date(2026, 10, 31), 2024), (date(2026, 11, 1), 2025)):
        monkeypatch.setattr(benefit_providers, "_today", lambda day=day: day)
        site = Site(Files(2023), Files(2024), Files(2025))
        for files in site.years.values():
            files.plan(1, "HAZEL LLC")
        http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
        result = asyncio.run(
            call_adapter(build_adapters(settings, http)[0], PLANS, {"employer": "Hazel"})
        )
        assert result.data["plan_year"] == year
        assert f"start after January {year}" in result.data["note"]


def test_each_file_is_read_once_and_only_when_needed(site: Site, ask: Ask) -> None:
    ask(PLANS, employer="Nobody Here", plan_year=2025)
    assert site.asked and set(site.asked) == {"F_5500 2025"}
    ask(RENEWALS)
    assert {name.split()[0] for name in site.asked} == {"F_5500", "F_SCH_A", "F_SCH_A_PART1"}
    ask(CLIENTS, vendor="Northwind")
    ask(PLANS, employer="Acme Builders", plan_year=2025)
    assert {name.split()[0] for name in site.asked} == set(COLUMNS)
    before = len(site.asked)
    ask(CLIENTS, vendor="Harbor Advisors", role="investment_adviser")
    assert len(site.asked) == before
    assert Counter(site.asked)["F_SCH_A 2025"] == 1


def test_questions_asked_together_share_the_files(adapter: Any, site: Site) -> None:
    async def both() -> list[Any]:
        return await asyncio.gather(
            call_adapter(adapter, PLANS, {"employer": "Acme Builders"}),
            call_adapter(adapter, CLIENTS, {"vendor": "Bright Benefits"}),
        )

    plans, clients = asyncio.run(both())
    assert (plans.data["total"], clients.data["total"]) == (2, 6)
    assert set(Counter(site.asked).values()) == {1}
    # Nothing in the older schedules belongs to this company.
    assert [name for name in site.asked if name.endswith("2024")] == ["F_5500 2024"]


def test_pages_and_sources(adapter: Any) -> None:
    options = {"vendor": "Bright Benefits", "role": "broker", "benefit": "dental", "limit": 2}
    first = asyncio.run(call_adapter(adapter, CLIENTS, options))
    assert (first.page.total, first.page.next_cursor) == (5, "2")
    last = asyncio.run(call_adapter(adapter, CLIENTS, {**options, "offset": 4}))
    assert last.page.next_cursor is None
    root = "https://www.askebsa.dol.gov/FOIA%20Files/2025/Latest/"
    assert first.source_urls == [
        f"{root}{name}_2025_Latest.zip" for name in ("F_5500", "F_SCH_A", "F_SCH_A_PART1")
    ]
    item = first.primitives[0]
    assert (item.name, item.location) == ("CEDAR HOSPITAL", "AUSTIN, TX")
    assert item.identifiers["ein"] == "00-0000005"
    plans = asyncio.run(call_adapter(adapter, PLANS, {"employer": "Acme Builders", "limit": 1}))
    assert plans.page.next_cursor == "1"
    assert "1 more plans fit. Set offset to 1" in plans.data["note"]


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (PLANS, {}),
        (PLANS, {"employer": "Acme", "ein": "01-0000001"}),
        (PLANS, {"ein": "123"}),
        (PLANS, {"employer": "Acme", "state": "Narnia"}),
        (PLANS, {"employer": "Acme", "plan_year": 2009}),
        (PLANS, {"employer": "Acme", "limit": 51}),
        (PLANS, {"employer": "Acme", "rows_per_plan": 501}),
        (CLIENTS, {"vendor": "Acme", "role": "payroll"}),
        (CLIENTS, {"vendor": "Acme", "role": "auditor", "benefit": "health"}),
        (CLIENTS, {"vendor": "Acme", "role": "lawyer", "renewal_month": 1}),
        (CLIENTS, {"vendor": "Acme", "limit": 101}),
        (CLIENTS, {"vendor": "Acme", "offset": 300_001}),
        (RENEWALS, {"renewal_month": 13}),
        (RENEWALS, {"min_people": 10, "max_people": 5}),
        (RENEWALS, {"min_people": 10_000_001}),
        (RENEWALS, {"city": "Austin, TX", "state": "OK"}),
        (RENEWALS, {"naics": "2"}),
    ],
)
def test_options_that_cannot_work_are_refused(
    site: Site, ask: Ask, capability: str, options: dict[str, Any]
) -> None:
    with pytest.raises((ValidationError, InvalidOptions)):
        ask(capability, **options)
    assert not site.asked


def test_words_that_mean_nothing_here_are_refused(ask: Ask) -> None:
    with pytest.raises(InvalidOptions, match="not a known kind of business"):
        ask(RENEWALS, industry="zzzz qqqq")
    with pytest.raises(InvalidOptions, match="letter or number"):
        ask(CLIENTS, vendor="&&")


def test_a_year_without_files_names_one_that_has_them(ask: Ask) -> None:
    with pytest.raises(InvalidOptions, match=r"no files for plan year 2030\. Try 2025"):
        ask(RENEWALS, plan_year=2030)


def test_a_missing_file_of_a_published_year_is_not_the_callers_fault(site: Site, ask: Ask) -> None:
    """X5. Nobody asked for the year, and the year that just failed is no advice."""
    site.years.clear()
    for options, other in (({}, r"202[45]"), ({"plan_year": 2025}, "2024")):
        with pytest.raises(UpstreamError, match=rf"later, or set plan_year to {other}") as caught:
            ask(CLIENTS, vendor="sample", **options)
        assert caught.value.retryable
        assert not isinstance(caught.value, InvalidOptions)


@pytest.mark.parametrize("status", [403, 500])
def test_a_refusal_is_reported(site: Site, ask: Ask, status: int) -> None:
    site.change = lambda table, content: status
    with pytest.raises(PergamonError) as caught:
        ask(RENEWALS)
    assert not isinstance(caught.value, InvalidOptions)


def _flip(content: bytes) -> bytes:
    """Break one stored check value and leave the packed text alone."""
    spot = content.index(b"PK\x01\x02", content.index(b"PK\x01\x02") + 1) + 16
    return content[:spot] + bytes([content[spot] ^ 1]) + content[spot + 1 :]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda content: b"<html>busy</html>", "not a ZIP"),
        (_flip, "damaged"),
    ],
)
def test_a_damaged_file_is_not_trusted(
    site: Site, ask: Ask, change: Callable[[bytes], bytes], message: str
) -> None:
    site.change = lambda table, content: change(content) if table == "F_SCH_A" else content
    with pytest.raises(UpstreamError, match=message):
        ask(RENEWALS)


def test_a_changed_layout_is_reported(
    site: Site, ask: Ask, monkeypatch: pytest.MonkeyPatch
) -> None:
    columns = [c for c in COLUMNS["F_SCH_A"] if c != "INS_POLICY_TO_DATE"]
    monkeypatch.setitem(COLUMNS, "F_SCH_A", columns)
    for row in site.years["2025"].rows["F_SCH_A"]:
        del row["INS_POLICY_TO_DATE"]
    with pytest.raises(UpstreamError, match="no longer has these columns.*INS_POLICY_TO_DATE"):
        ask(RENEWALS)


def test_schedules_of_another_release_are_not_mixed(site: Site, ask: Ask) -> None:
    for row in site.years["2025"].rows["F_SCH_A"]:
        row["ACK_ID"] = row["ACK_ID"].replace("NAL", "NEW")
    with pytest.raises(UpstreamError, match="replacing its files"):
        ask(RENEWALS)


def test_a_file_that_is_too_large_is_refused(ask: Ask, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(benefit_providers, "_MAX_UNPACKED", 1_000)
    with pytest.raises(UpstreamError, match="too large to unpack"):
        ask(RENEWALS)
