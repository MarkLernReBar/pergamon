"""Who sells, insures, runs and audits a company's benefit plans, from Form 5500 filings.

Every larger US benefit plan files Form 5500 each year. The Labor Department posts the filings of
one plan year as ZIP files, one for the main form and one for each schedule. There is no search
API. Schedule A names insurers and brokers, Schedule C names recordkeepers, advisers and other
vendors, and Schedule H names the auditor.

A plan whose year starts in July files up to nine months after one that starts in January. So a
company is looked up in the two newest years together. Late filings for much older years sit in the
same files and are left out.

The ZIP files are kept in memory as published, about 80 MB for one year. A marker every half
megabyte lets a later call unpack only the part that holds the rows it needs. Short lists of names
sit beside them for searching. The short form for small plans names no vendors and its file is
137 MB, so it is left out.
"""

from __future__ import annotations

import asyncio
import calendar
import csv
import io
import json
import re
import unicodedata
import zipfile
import zlib
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from difflib import get_close_matches
from functools import cached_property, lru_cache
from importlib import resources
from itertools import accumulate
from operator import itemgetter
from typing import Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.company_names import full_words
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, free_memory, read_file
from pergamon.providers.sba_loans import _industry_codes

HOST = "www.askebsa.dol.gov"
_ROOT = f"https://{HOST}/FOIA%20Files"
_AGENCY = "The Labor Department"
_FIRST_YEAR = 2010
_MAX_FILE_BYTES = 60_000_000
_MAX_UNPACKED = 400_000_000
_PIECE = 524_288
_YEARS_KEPT = 2
_MAX_NAMES = 15
_FEW = 10  # With fewer plans than this, a typing slip is likely.
_MANY = 1_000  # With fewer than this, a shorter name can match ten times as many.
_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "northern mariana islands": "MP",
}

_MAIN = "F_5500"
_INSURANCE = "F_SCH_A"
_BROKERS = "F_SCH_A_PART1"
_PAID = "F_SCH_C_PART1_ITEM2"
_CODES = "F_SCH_C_PART1_ITEM2_CODES"
_DISCLOSED = "F_SCH_C_PART1_ITEM1"
_INDIRECT = "F_SCH_C_PART1_ITEM3"
_INDIRECT_CODES = "F_SCH_C_PART1_ITEM3_CODES"
_WITHHELD = "F_SCH_C_PART2"
_REPLACED = "F_SCH_C_PART3"
_FINANCES = "F_SCH_H"
_SCHEDULES = (
    _INSURANCE,
    _BROKERS,
    _PAID,
    _CODES,
    _DISCLOSED,
    _INDIRECT,
    _INDIRECT_CODES,
    _WITHHELD,
    _REPLACED,
    _FINANCES,
)
# In the order of the columns that start with WLFR_BNFT.
_BENEFITS = {
    "WLFR_BNFT_HEALTH_IND": "health",
    "WLFR_BNFT_DENTAL_IND": "dental",
    "WLFR_BNFT_VISION_IND": "vision",
    "WLFR_BNFT_LIFE_INSUR_IND": "life",
    "WLFR_BNFT_TEMP_DISAB_IND": "short_term_disability",
    "WLFR_BNFT_LONG_TERM_DISAB_IND": "long_term_disability",
    "WLFR_BNFT_UNEMP_IND": "unemployment",
    "WLFR_BNFT_DRUG_IND": "prescription_drug",
    "WLFR_BNFT_STOP_LOSS_IND": "stop_loss",
    "WLFR_BNFT_HMO_IND": "hmo",
    "WLFR_BNFT_PPO_IND": "ppo",
    "WLFR_BNFT_INDEMNITY_IND": "indemnity",
    "WLFR_BNFT_OTHER_IND": "other",
}
_PEOPLE = ("TOT_ACTIVE_PARTCP_CNT", "TOT_PARTCP_BOY_CNT")
_STATE = ("SPONS_DFE_MAIL_US_STATE", "SPONS_DFE_LOC_US_STATE")
_FLAGS = tuple(_BENEFITS)
_START = "FORM_PLAN_YEAR_BEGIN_DATE"
# The columns kept ready for searching. The rest of a row is unpacked when it is shown.
_INDEXED: dict[str, tuple[str | tuple[str, ...], ...]] = {
    _MAIN: (
        "SPONSOR_DFE_NAME",
        "SPONS_DFE_DBA_NAME",
        "SPONS_DFE_EIN",
        "SPONS_DFE_PN",
        _START,
        "SPONS_DFE_MAIL_US_CITY",
        "BUSINESS_CODE",
        "TYPE_PLAN_ENTITY_CD",
        "FINAL_FILING_IND",
        _STATE,
        _PEOPLE,
    ),
    _INSURANCE: ("INS_CARRIER_NAME", "INS_POLICY_TO_DATE", "FORM_ID", _FLAGS),
    _BROKERS: ("INS_BROKER_NAME", "FORM_ID"),
    _PAID: ("PROVIDER_OTHER_NAME",),
    _DISCLOSED: ("PROVIDER_ELIGIBLE_NAME",),
    _FINANCES: ("ACCOUNTANT_FIRM_NAME",),
}
# The files cut names at these lengths.
_LONG_NAME, _SHORT_NAME = 70, 35
_LONG_NAMES = ("SPONSOR_DFE_NAME", "SPONS_DFE_DBA_NAME", "INS_CARRIER_NAME")
# Columns that a schedule needs for the answers beside the indexed ones.
_NEEDED = {
    _MAIN: ("PLAN_NAME", "FORM_TAX_PRD", "SPONS_DFE_PHONE_NUM"),
    _INSURANCE: ("INS_BROKER_COMM_TOT_AMT", "WLFR_TOT_CHARGES_PAID_AMT"),
    _BROKERS: ("INS_BROKER_COMM_PD_AMT", "INS_BROKER_FEES_PD_AMT"),
    _PAID: ("ROW_ORDER", "PROVIDER_OTHER_DIRECT_COMP_AMT", "PROV_OTHER_TOT_IND_COMP_AMT"),
    _CODES: ("ROW_ORDER", "SERVICE_CODE"),
    _DISCLOSED: ("PROVIDER_ELIGIBLE_EIN",),
    _INDIRECT: ("ROW_ORDER", "PROVIDER_INDIRECT_NAME", "PROVIDER_PAYOR_NAME"),
    _INDIRECT_CODES: ("ROW_ORDER", "SERVICE_CODE"),
    _WITHHELD: ("PROVIDER_FAIL_NAME", "PROVIDER_FAIL_INFO_TEXT"),
    _REPLACED: ("PROVIDER_TERM_NAME", "PROVIDER_TERM_TEXT"),
    _FINANCES: ("ACCOUNTANT_FIRM_EIN", "TOT_ASSETS_EOY_AMT"),
}

_PLAN_FIELDS = {
    "SPONSOR_DFE_NAME": "employer",
    "SPONS_DFE_DBA_NAME": "doing_business_as",
    "SPONS_DFE_EIN": "ein",
    "SPONS_DFE_PHONE_NUM": "phone",
    "SPONS_DFE_MAIL_US_CITY": "city",
    "SPONS_DFE_MAIL_US_STATE": "state",
    "BUSINESS_CODE": "naics_code",
    "PLAN_NAME": "plan_name",
    "SPONS_DFE_PN": "plan_number",
    "TOT_ACTIVE_PARTCP_CNT": "active_participants",
    "FORM_PLAN_YEAR_BEGIN_DATE": "plan_year_start",
    "FORM_TAX_PRD": "plan_year_end",
    "DATE_RECEIVED": "filed_date",
    "ACK_ID": "filing_id",
}
_MORE_PLAN_FIELDS = {
    "SPONS_DFE_CARE_OF_NAME": "care_of",
    "PLAN_EFF_DATE": "plan_started",
    "TOT_PARTCP_BOY_CNT": "participants_at_start",
    "TOT_ACT_PARTCP_BOY_CNT": "active_participants_at_start",
    "TOT_ACT_RTD_SEP_BENEF_CNT": "participants_at_end",
    "RTD_SEP_PARTCP_RCVG_CNT": "retired_receiving_benefits",
    "RTD_SEP_PARTCP_FUT_CNT": "left_with_future_benefits",
    "BENEF_RCVG_BNFT_CNT": "survivors_receiving_benefits",
    "SEP_PARTCP_PARTL_VSTD_CNT": "left_before_fully_vested",
    "PARTCP_ACCOUNT_BAL_CNT_BOY": "participants_with_balances_at_start",
    "PARTCP_ACCOUNT_BAL_CNT": "participants_with_balances",
    "CONTRIB_EMPLRS_CNT": "contributing_employers",
    "TYPE_PENSION_BNFT_CODE": "pension_codes",
    "TYPE_WELFARE_BNFT_CODE": "welfare_codes",
    "COLLECTIVE_BARGAIN_IND": "union_plan",
    "LAST_RPT_SPONS_NAME": "earlier_employer_name",
    "LAST_RPT_SPONS_EIN": "earlier_ein",
    "ADMIN_NAME": "administrator",
    "ADMIN_EIN": "administrator_ein",
    "ADMIN_PHONE_NUM": "administrator_phone",
}
# How the form says that benefits are paid. A plan paid from company money is self-funded.
_PAID_FROM = {
    "BENEFIT_INSURANCE_IND": "insurance",
    "BENEFIT_SEC412_IND": "insurance contracts that hold the pension",
    "BENEFIT_TRUST_IND": "trust",
    "BENEFIT_GEN_ASSET_IND": "the employer's own money",
}
_PLAN_MARKS = {
    "INITIAL_FILING_IND": "first_filing",
    "AMENDED_IND": "amended",
    "FINAL_FILING_IND": "plan_ended",
}
_SIGNERS = {
    "signed_for_plan": ("ADMIN_SIGNED_NAME", "ADMIN_MANUAL_SIGNED_NAME"),
    "signed_for_employer": ("SPONS_SIGNED_NAME", "SPONS_MANUAL_SIGNED_NAME"),
}
_CONTRACT_FIELDS = {
    "INS_CARRIER_NAME": "insurer",
    "INS_CARRIER_EIN": "insurer_ein",
    "INS_CARRIER_NAIC_CODE": "insurer_company_code",
    "INS_CONTRACT_NUM": "contract_number",
    "INS_PRSN_COVERED_EOY_CNT": "people_covered",
    "INS_POLICY_FROM_DATE": "policy_start",
    "INS_POLICY_TO_DATE": "policy_end",
    "WLFR_TYPE_BNFT_OTH_TEXT": "other_benefits",
    "INS_BROKER_COMM_TOT_AMT": "commissions",
    "INS_BROKER_FEES_TOT_AMT": "broker_fees",
}
# These are left out when they are 0 or blank.
_CONTRACT_AMOUNTS = {
    "WLFR_TOT_CHARGES_PAID_AMT": "premiums_paid",
    "WLFR_TOT_EARNED_PREM_AMT": "premiums_earned",
    "WLFR_CLAIMS_PAID_AMT": "claims_paid",
    "WLFR_INCURRED_CLAIM_AMT": "claims_incurred",
    "WLFR_RET_COMMISSIONS_AMT": "commissions_kept_from_premiums",
    "WLFR_RET_ADMIN_AMT": "admin_charges",
    "WLFR_RET_OTH_COST_AMT": "other_acquisition_costs",
    "WLFR_RET_OTH_EXPENSE_AMT": "other_expenses",
    "WLFR_RET_TAXES_AMT": "taxes",
    "WLFR_RET_CHARGES_AMT": "risk_charges",
    "WLFR_RET_OTH_CHRGS_AMT": "other_charges",
    "WLFR_RET_TOT_AMT": "total_kept_by_insurer",
    "WLFR_REFUND_AMT": "refunds",
    "WLFR_CLAIMS_RESERVE_AMT": "claims_reserve",
    "WLFR_OTH_RESERVE_AMT": "other_reserves",
    "WLFR_DIVNDS_DUE_AMT": "dividends_due",
    "WLFR_ACQUIS_COST_AMT": "acquisition_costs",
    "PENSION_PREM_PAID_TOT_AMT": "annuity_premiums_paid",
    "PENSION_EOY_GEN_ACCT_AMT": "value_in_general_account",
    "PENSION_EOY_SEP_ACCT_AMT": "value_in_separate_accounts",
    "PENSION_CONTRIB_DEP_AMT": "contributions",
    "PENSION_INT_CR_DUR_YR_AMT": "interest_credited",
    "PENSION_BNFTS_DSBRSD_AMT": "benefits_paid",
    "PENSION_ADMIN_CHRG_AMT": "contract_charges",
    "PENSION_EOY_BAL_AMT": "contract_balance",
}
_FINANCE_AMOUNTS = {
    "TOT_ASSETS_EOY_AMT": "plan_assets",
    "TOT_CONTRIB_AMT": "contributions",
    "EMPLR_CONTRIB_INCOME_AMT": "employer_contributions",
    "PARTICIPANT_CONTRIB_AMT": "participant_contributions",
    "TOT_DISTRIB_BNFT_AMT": "benefits_paid",
    "IQPA_AUDIT_FEES_AMT": "audit_fees",
    "OTH_RECORDKEEPING_FEES_AMT": "recordkeeping_fees",
    "CONTRACT_ADMIN_FEES_AMT": "administrator_fees",
    "INVST_MGMT_FEES_AMT": "investment_fees",
    "TRUSTEE_CUSTODIAL_FEES_AMT": "trustee_and_custodian_fees",
    "ACTUARIAL_FEES_AMT": "actuary_fees",
    "LEGAL_FEES_AMT": "legal_fees",
    "VALUATION_APPRAISAL_FEES_AMT": "valuation_fees",
    "PROFESSIONAL_FEES_AMT": "professional_fees",
    "SALARIES_ALLOWANCES_AMT": "salaries",
    "OTHER_ADMIN_FEES_AMT": "other_fees",
    "TOT_ADMIN_EXPENSES_AMT": "total_plan_expenses",
    "PLAN_INS_FDLTY_BOND_AMT": "fidelity_bond",
}
_BROKER_FIELDS = {
    "INS_BROKER_NAME": "name",
    "INS_BROKER_COMM_PD_AMT": "commissions",
    "INS_BROKER_FEES_PD_AMT": "fees",
    "INS_BROKER_FEES_PD_TEXT": "fees_paid_for",
}
_VENDOR_FIELDS = {
    "PROVIDER_OTHER_NAME": "name",
    "PROVIDER_OTHER_EIN": "ein",
    "PROVIDER_OTHER_RELATION": "relation_to_plan",
    "PROVIDER_OTHER_DIRECT_COMP_AMT": "direct_pay",
    "PROV_OTHER_TOT_IND_COMP_AMT": "indirect_pay",
    "PROV_OTHER_INDIRECT_COMP_IND": "gets_indirect_pay",
    "PROVIDER_OTHER_AMT_FORMULA_IND": "gave_formula_not_amount",
}
_INDIRECT_FIELDS = {
    "PROVIDER_INDIRECT_NAME": "name",
    "PROVIDER_PAYOR_NAME": "paid_by",
    "PROVIDER_PAYOR_EIN": "paid_by_ein",
    "PROVIDER_INDIRECT_COMP_AMT": "amount",
    "PROVIDER_COMP_EXPLAIN_TEXT": "explanation",
}
_DISCLOSED_FIELDS = {"PROVIDER_ELIGIBLE_NAME": "name", "PROVIDER_ELIGIBLE_EIN": "ein"}
_REPLACED_FIELDS = {
    "PROVIDER_TERM_NAME": "name",
    "PROVIDER_TERM_EIN": "ein",
    "PROVIDER_TERM_POSITION": "position",
    "PROVIDER_TERM_PHONE_NUM": "phone",
    "PROVIDER_TERM_TEXT": "reason",
}
_WITHHELD_FIELDS = {
    "PROVIDER_FAIL_NAME": "name",
    "PROVIDER_FAIL_EIN": "ein",
    "PROVIDER_FAIL_SRVC_CODE": "service_codes",
    "PROVIDER_FAIL_INFO_TEXT": "not_given",
}
_AUDITOR_FIELDS = {"ACCOUNTANT_FIRM_NAME": "name", "ACCOUNTANT_FIRM_EIN": "ein"}
_PLAN_ENTITIES = {
    "1": "multiemployer",
    "2": "single employer",
    "3": "multiple employer",
    "4": "trust or pooled account",
}
_POOLED = "4"
_PLAN_TYPES = {
    "1C": "cash balance",
    "2E": "profit sharing",
    "2J": "401(k)",
    "2L": "403(b)",
    "2M": "403(b)",
    "2O": "ESOP",
    "2P": "ESOP",
    "4A": "health",
    "4B": "life insurance",
    "4C": "supplemental unemployment",
    "4D": "dental",
    "4E": "vision",
    "4F": "short term disability",
    "4G": "prepaid legal",
    "4H": "long term disability",
    "4I": "severance",
    "4J": "apprenticeship and training",
    "4K": "scholarship",
    "4L": "death benefits",
}
_OPINIONS = {"1": "unmodified", "2": "qualified", "3": "disclaimer", "4": "adverse"}
_BROKER_TYPES = {
    "1": "bank",
    "2": "trust company",
    "3": "insurance agent or broker",
    "4": "other agent or broker",
    "5": "third party administrator",
    "6": "mutual fund company",
    "7": "investment manager or adviser",
    "8": "labor union",
    "9": "foreign firm",
    "0": "other",
}
_SERVICES = {
    "10": "accounting and audit",
    "11": "actuary",
    "12": "claims processing",
    "13": "contract administrator",
    "14": "plan administrator",
    "15": "recordkeeping",
    "16": "consulting",
    "17": "pension consulting",
    "18": "custodian",
    "19": "securities custodian",
    "20": "individual trustee",
    "21": "bank or trust company trustee",
    "22": "insurance agent or broker",
    "23": "insurance services",
    "24": "discretionary trustee",
    "25": "directed trustee",
    "26": "investment advice to participants",
    "27": "investment advice to the plan",
    "28": "investment management",
    "29": "legal",
    "30": "plan employee",
    "31": "named fiduciary",
    "32": "real estate brokerage",
    "33": "securities brokerage",
    "34": "valuation",
    "35": "employee of the employer",
    "36": "copying",
    "37": "participant loans",
    "38": "participant communication",
    "40": "foreign firm",
    "49": "other services",
    "50": "direct payment from the plan",
    "51": "investment fees paid directly",
    "52": "investment fees paid indirectly",
    "53": "insurance commissions and fees",
    "54": "sales loads",
    "55": "other commissions",
    "56": "non-monetary pay",
    "57": "redemption fees",
    "58": "product termination fees",
    "59": "shareholder servicing fees",
    "60": "sub-transfer agency fees",
    "61": "finder fees",
    "62": "float revenue",
    "63": "distribution (12b-1) fees",
    "64": "recordkeeping fees",
    "65": "account maintenance fees",
    "66": "insurance mortality and expense charge",
    "67": "other insurance wrap fees",
    "68": "soft dollar commissions",
    "70": "consulting fees",
    "71": "securities commissions and fees",
    "72": "other investment fees",
    "73": "other insurance fees",
    "99": "other fees",
}
_ROLES: dict[str, frozenset[str]] = {
    "recordkeeper": frozenset({"15", "64"}),
    "investment_adviser": frozenset({"26", "27"}),
    "investment_manager": frozenset({"28", "51"}),
    "administrator": frozenset({"12", "13", "14"}),
    "auditor": frozenset({"10"}),
    "actuary": frozenset({"11"}),
    "consultant": frozenset({"16", "17", "70"}),
    "custodian_or_trustee": frozenset({"18", "19", "20", "21", "24", "25"}),
    "lawyer": frozenset({"29"}),
    "broker": frozenset({"22", "53"}),
}
_EMPLOYEES = frozenset({"30", "35"})
# Employees listed without a name, such as Employee ID 12 or Plan Employees.
_NUMBERED = re.compile(
    r"\W*(?:\d+|(?:.*\W)?EMPLOYEES?\W*(?:(?:ID|NO|NUMBER|FILE NUMBER)\W*)?[A-Z]{0,2}\d*[A-Z]?)\W*"
)
_FIRM_ENDING = re.compile(r"\b(?:INC|LLC|LLP|LTD|CORP|CORPORATION|CO|COMPANY|PC|PLLC)\W*$")

_SKIPPED = frozenset(
    "THE OF AND INC INCORPORATED LLC LLP LP LTD LIMITED CORP CORPORATION CO COMPANY COMPANIES PLLC "
    "PC NA".split()
)
# The files shorten long names, so both spellings are read as one word. A final S is dropped first.
_SHORT_WORDS = {
    "ADMINISTRATION": "ADMIN",
    "ADMINISTRATIVE": "ADMIN",
    "ADMINISTRATOR": "ADMIN",
    "ADVISER": "ADVISOR",
    "AGCY": "AGENCY",
    "AMER": "AMERICA",
    "ASSN": "ASSOCIATION",
    "ASSOC": "ASSOCIATE",
    "ASSUR": "ASSURANCE",
    "FIN": "FINANCIAL",
    "FT": "FORT",
    "GRP": "GROUP",
    "HLTH": "HEALTH",
    "INS": "INSURANCE",
    "INTL": "INTERNATIONAL",
    "INV": "INVESTMENT",
    "INVT": "INVESTMENT",
    "MGMT": "MANAGEMENT",
    "MGT": "MANAGEMENT",
    "MT": "MOUNT",
    "MUT": "MUTUAL",
    "NATL": "NATIONAL",
    "SAINT": "ST",
    "SERV": "SERVICE",
    "SVC": "SERVICE",
    "SVS": "SERVICE",
}
# Everyday names of vendors that the files list under another name.
_ALSO: dict[str, tuple[str, ...]] = {
    "Aflac": ("American Family Life Assurance",),
    "Arthur J Gallagher": ("Gallagher Benefit Services",),
    "Cigna Group": ("Cigna",),
    "Cigna Healthcare": ("Cigna",),
    "Elevance Health": ("Anthem",),
    "Empower Retirement": ("Empower",),
    "EPIC": ("Edgewood Partners",),
    "EY": ("Ernst & Young",),
    "Kaiser Permanente": ("Kaiser",),
    "Lincoln Financial": ("Lincoln National",),
    "Lincoln Financial Group": ("Lincoln Financial", "Lincoln National"),
    "MassMutual": ("Massachusetts Mutual",),
    "MetLife": ("Metropolitan Life",),
    "MMA": ("Marsh & McLennan Agency",),
    "Mutual of Omaha": ("United of Omaha",),
    "OneDigital": ("Digital Insurance",),
    "Principal Financial Group": ("Principal",),
    "Prudential Financial": ("Prudential",),
    "PwC": ("PricewaterhouseCoopers",),
    "Sun Life Financial": ("Sun Life",),
    "TIAA": ("Teachers Insurance and Annuity",),
    "UHC": ("UnitedHealthcare",),
    "UnitedHealth Group": ("UnitedHealthcare",),
    "Unum Group": ("Unum",),
    "Voya Financial": ("Voya",),
    "VSP": ("Vision Service Plan",),
    "WTW": ("Willis Towers Watson",),
}
# Wide words that the Census word list ties to one narrow code.
_SECTORS = {
    "CONTRACTOR": ("23",),
    "FINANCE": ("52",),
    "FINANCIAL SERVICE": ("52",),
    "INSURANCE": ("524",),
    "MEDICAL": ("621",),
    "PROFESSIONAL SERVICE": ("54",),
    "REAL ESTATE": ("531",),
}
# Form 5500 has its own codes for two groups of insurers.
_OWN_CODES = {"52411": "524140", "52412": "524150"}
_COMPANY_WORDS = frozenset(
    "401K ADMIN ADMINISTRATION ADMINISTRATORS ADVISERS ADVISOR ADVISORS ADVISORY AG AGCY AGENCY "
    "AGENT AGENTS ALLIANCE AMERICA AMERICAN ANNUITY APC ASSET ASSOC ASSOCIATES ASSOCIATION "
    "ASSURANCE ATTACHED BANK BCBS BENEFIT BENEFITS BLUE BLUECROSS BLUESHIELD BROKER BROKERAGE "
    "BROKERS BUSINESS CAPITAL CARE CENTER CERTIFIED CHARTERED CLINIC CO COMPANIES COMPANY "
    "CONSULTANTS CONSULTING CORP CORPORATE CORPORATION CPA CPAS DBA DENTAL DIGITAL ELECTRIC "
    "EMPLOYEE EMPLOYEES ENERGY ENTERPRISES EQUITY ERISA ESTATE FEES FIDUCIARY FIN FINANCIAL FIRM "
    "FIRST FUND FUNDS GENERAL GLOBAL GROUP GRP HEALTH HEALTHCARE HIGHMARK HOLDINGS HR INC "
    "INCORPORATED INDUSTRIES INDUSTRY INS INSTITUTE INSTITUTIONAL INSURANC INSURANCE "
    "INTERNATIONAL INV INVESTMENT INVESTMENTS INVESTORS LAW LC LIFE LIMITED LLC LLP LOCAL LP LTD "
    "MANAGEMENT MARKETING MEDICAL MGMT MUTUAL NA NATIONAL NETWORK OF OFFICE OTHER OTHERS PA "
    "PARTNERS PAYROLL PC PENSION PLAN PLANNING PLANS PLC PLLC PLLP PROCESSING PROFESSIONAL PS "
    "RESEARCH RESOURCES RETIREMENT RISK RX SC SCHOOL SECURITIES SERV SERVICE SERVICES SHIELD "
    "SOLUTIONS STATE STRATEGIC STRATEGIES SVC SVCS SYSTEM SYSTEMS TECHNOLOGIES THE TOWERS TPA "
    "TRUST UNION UNITED UNIVERSITY USA VARIOUS VENTURE VISION WEALTH".split()
)
# Firms that are named like people. These are the ones listed most often.
_KNOWN_FIRMS = re.compile(
    r"^(?:ACRISURE|AON|ARTHUR J GALLAGHER|ASCENSUS|ASSUREDPARTNERS|BAKER NEWMAN NOYES"
    r"|BAKER TILLY|BARNES DENNIG|BENNETT THRASHER|BNY|BOKF|BROWN PLUS|CALVETTI FERGUSON"
    r"|CHARLES SCHWAB|CHERRY BEKAERT|CITRIN COOPERMAN|CLARK NUBER|CLARK SCHAEFER HACKETT"
    r"|CLIFTON ?LARSON ?ALLEN|COHN ?REZNICK|CONRAD SIEGEL|CVS CAREMARK|EDWARD JONES"
    r"|EIDE BAILLY|ERNST YOUNG|EXPRESS SCRIPTS|FIDELITY|FORVIS|FRANKLIN TEMPLETON|FUTUREPLAN"
    r"|GOLDMAN SACHS|GRANT THORNTON|HUB|HUMAN INTEREST|INVESCO|IRON MOUNTAIN|J ?P MORGAN"
    r"|JOHN HANCOCK|KREISCHER MILLER|LOOMIS SAYLES|MERRILL LYNCH|MOORE COLSON|MORGAN STANLEY"
    r"|MOSS ADAMS|NEUBERGER BERMAN|ONEDIGITAL|PACKER THOMAS|PKF|PLANTE MORAN|PRUDENTIAL"
    r"|RAYMOND JAMES|RUBIN ?BROWN|SCHNEIDER DOWNS|T ROWE PRICE|TIAA|WARREN AVERETT"
    r"|WELLS FARGO|WINDHAM BRANNON)\b"
)
_PERSONAL = "This may be one person. The name and address may be personal."
_SIGNER_LABEL = "These people signed the form. Their names are personal."

_SOURCE_NOTE = (
    "Employers report this themselves on Form 5500. It shows the vendors of the plan_year of "
    "each plan, so a later change of broker, insurer or recordkeeper is not in it. "
    "active_participants counts people in that plan, not all employees. Long vendor names are cut "
    "at 35 letters. Not every company is here. Plans with fewer than 100 people can file the "
    "short Form 5500-SF, which names no vendors and is not read. Small insured health plans file "
    "nothing."
)
_RENEWAL_NOTE = (
    "renewal_month is the month after the reported policy year ends. The end date is of the year "
    "reported, and most policies renew each year on the same date."
)
_SUMMARY_NOTE = (
    "In vendors, paid is the premiums of an insurer, the commissions and fees of a broker, and the "
    "direct and indirect pay of the others. A vendor with two roles has the same pay under both."
)
_PAID_NOTE = (
    "Schedule C lists vendors that got $5,000 or more from or through a plan with 100 or more "
    "people. A vendor that the employer pays itself is not listed. There is no code for payroll, "
    "so a payroll firm shows up under another service."
)

Role = Literal[
    "broker",
    "insurer",
    "recordkeeper",
    "investment_adviser",
    "investment_manager",
    "administrator",
    "auditor",
    "actuary",
    "consultant",
    "custodian_or_trustee",
    "lawyer",
]
Benefit = Literal[
    "health",
    "dental",
    "vision",
    "life",
    "short_term_disability",
    "long_term_disability",
    "prescription_drug",
    "stop_loss",
    "hmo",
    "ppo",
    "indemnity",
    "other",
]
Row = dict[str, str]
_Filing = tuple[int, int]  # The plan year of a file, and the number of the filing in it.
Facts = dict[str, JsonValue]


def _state(value: str) -> str | None:
    plain = " ".join(re.findall(r"[a-z]+", value.casefold().replace(".", "")))
    code = US_STATES.get(plain) or _TERRITORIES.get(plain) or plain.upper()
    return code if code in STATE_CODES or code in _TERRITORIES.values() else None


class _Options(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description="State of the employer, such as Texas or TX.",
    )
    plan_year: int | None = Field(
        default=None,
        ge=_FIRST_YEAR,
        le=2100,
        description=(
            "Year in which the plan's 12 months start. Leave out for the newest year that most "
            "of these plans have filed for."
        ),
    )

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        code = _state(value) if value else None
        if value and not code:
            raise ValueError("Use a US state or territory such as Texas, TX or PR")
        return code


_OFFSET = Field(default=0, ge=0, le=300_000, description="How many plans to skip.")


class PlanVendors(_Options):
    employer: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Company name in any spelling, such as Dollar General or Wal-Mart.",
    )
    ein: str | None = Field(
        default=None,
        pattern=r"^\d{2}-?\d{7}$",
        description="The employer's tax number, such as 61-0502302.",
    )
    rows_per_plan: int = Field(
        default=10,
        ge=1,
        le=500,
        description="Most insurance contracts, vendors and payments to list for each plan.",
    )
    limit: int = Field(default=5, ge=1, le=50, description="How many plans to return.")
    offset: int = _OFFSET

    @model_validator(mode="after")
    def _one(self) -> PlanVendors:
        if bool(self.employer) == bool(self.ein):
            raise ValueError("Give either employer or ein")
        return self


class _Market(_Options):
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City of the employer, such as Austin or Austin, TX.",
    )
    min_people: int | None = Field(
        default=None, ge=0, le=10_000_000, description="Fewest active people in the plan."
    )
    max_people: int | None = Field(
        default=None, ge=0, le=10_000_000, description="Most active people in the plan."
    )
    industry: str | None = Field(
        default=None,
        min_length=3,
        max_length=80,
        description="Kind of business in plain words, such as construction, trucking or hospitals.",
    )
    naics: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description="NAICS industry code or its first digits, such as 622 or 238.",
    )
    benefit: Benefit | None = Field(
        default=None, description="Kind of insurance, such as health, dental or life."
    )
    renewal_month: int | None = Field(
        default=None,
        ge=1,
        le=12,
        description=(
            "Month in which the next policy year starts. Use 1 for policy years that end on "
            "December 31."
        ),
    )
    sort: Literal["largest", "smallest"] = Field(
        default="largest", description="Plans with the most or the fewest active people first."
    )
    limit: int = Field(default=10, ge=1, le=100, description="How many plans to return.")
    offset: int = _OFFSET

    @model_validator(mode="before")
    @classmethod
    def _city_with_state(cls, data: Any) -> Any:
        """Read Austin, TX as a city and a state."""
        if isinstance(data, dict) and isinstance(data.get("city"), str):
            city, comma, state = data["city"].rpartition(",")
            if comma and _state(state):
                if data.get("state") and _state(str(data["state"])) != _state(state):
                    raise ValueError("city and state name two different states")
                data = {**data, "city": city, "state": state}
        return data

    @model_validator(mode="after")
    def _sizes_in_order(self) -> _Market:
        low, high = self.min_people, self.max_people
        if low is not None and high is not None and low > high:
            raise ValueError("min_people is larger than max_people")
        return self


class VendorClients(_Market):
    vendor: str = Field(
        min_length=2,
        max_length=120,
        description="Name of the broker, insurer, recordkeeper, adviser or audit firm.",
    )
    role: Role | None = Field(
        default=None,
        description="What the vendor does for the plan. Leave out for every role.",
    )

    @model_validator(mode="after")
    def _insurance_only(self) -> VendorClients:
        if (self.benefit or self.renewal_month) and self.role not in (None, "broker", "insurer"):
            raise ValueError("Only insurance has a benefit or renewal_month. Use broker or insurer")
        return self


class RenewalSearch(_Market):
    pass


def _not_due(year: int) -> str:
    return f"Plan years that start after January {year} are mostly not due yet."


def _today() -> date:
    return datetime.now(UTC).date()


def _newest_year() -> int:
    """Plans of a calendar year have until October 15 of the next year to file."""
    today = _today()
    return today.year - (1 if today.month >= 11 else 2)


def _of_year(main: _Table, year: int) -> Callable[[int], bool]:
    """Leaves out late filings for older years. A year that runs into the asked one is kept."""
    return main[_START].test(lambda start: not start or start > f"{year - 1}-01-01")


def _file_url(year: int, table: str) -> str:
    return f"{_ROOT}/{year}/Latest/{table}_{year}_Latest.zip"


def _fold(text: str) -> str:
    if text.isascii():
        return text.upper()
    plain = unicodedata.normalize("NFKD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).upper()


def _letters(name: str) -> str:
    """O'Neil reads as ONEIL and L.L.C. as LLC."""
    text = re.sub(r"['\u2019`]", "", _fold(name))
    return re.sub(r"\b(?:[A-Z]\.){2,}", lambda found: found[0].replace(".", ""), text)


@lru_cache(maxsize=50_000)
def _word(word: str) -> str:
    # BROS is BROTHERS and CONSTR is CONSTRUCTION. The table below has its own short forms.
    if word not in _SHORT_WORDS:
        word = full_words([word])[0]
    if len(word) > 3 and word.endswith("S") and not word.endswith("SS"):
        word = word[:-1]
    return _SHORT_WORDS.get(word, word)


def _spelled(name: str) -> list[str]:
    """The words of a name, so that Svcs, Services and Service, or A.B. and AB, read the same."""
    text = re.sub(r"\bBCBS", "BLUE CROSS BLUE SHIELD ", _letters(name))
    words = re.findall(r"[A-Z0-9]+", text)
    return [_word(word) for word in words if word not in _SKIPPED] or words


def _joined(name: str) -> str:
    return "".join(_spelled(name))


def _other_names(typed: str) -> list[str]:
    """MetLife of Texas is also Metropolitan Life of Texas."""
    words = typed.split()
    spans = [(i, j) for i in range(len(words)) for j in range(i + 1, len(words) + 1)]
    for name in sorted(_ALSO, key=len, reverse=True):
        for i, j in spans:
            if _joined(" ".join(words[i:j])) == _joined(name):
                return [" ".join([*words[:i], other, *words[j:]]) for other in _ALSO[name]]
    return []


def _shorter_names(typed: str) -> list[str]:
    """Voya Retirement Advisors, then Voya Retirement, then Voya. First American has none."""
    words = [(word, re.sub(r"\W", "", _fold(word))) for word in typed.split()]
    generic = _COMPANY_WORDS | _SKIPPED | {"CROSS", ""}
    return [
        " ".join(word for word, _ in words[:end])
        for end in range(len(words) - 1, 0, -1)
        if words[end - 1][1] not in _SKIPPED and any(w not in generic for _, w in words[:end])
    ]


def _name_pattern(words: Sequence[str]) -> str:
    """The words side by side, with a gap allowed at any letter as in United Healthcare.

    The tilde marks a published name that was cut, which may stop after any whole word.
    """
    pattern, letters = " ", sum(map(len, words))
    for number, word in reversed(list(enumerate(words))):
        rest = pattern
        if number < len(words) - 1:
            rest = rf"(?: ~| ?{pattern})" if letters >= 12 else f" ?{pattern}"
        pattern = " ?".join(word) + rest
        letters -= len(word)
    return f" {pattern}"


def _columns(each: str | tuple[str, ...]) -> tuple[str, ...]:
    return (each,) if isinstance(each, str) else each


class _Column:
    """One column of a table, with each different value kept once."""

    def __init__(self, places: Sequence[int], width: int) -> None:
        self._cell, self._width = itemgetter(*places), width
        self._known: defaultdict[Any, int] = defaultdict()
        self._known.default_factory = self._known.__len__
        self.codes = array("I")
        self.values: list[Any] = []

    def add(self, rows: list[list[str]]) -> None:
        self.codes.extend(map(self._known.__getitem__, map(self._cell, rows)))

    def close(self) -> None:
        """Every row is in. The lookup table is large and no longer needed."""
        self.values = list(self._known)
        self._known.clear()

    def __getitem__(self, row: int) -> Any:
        return self.values[self.codes[row]]

    def test(self, fits: Callable[[Any], bool]) -> Callable[[int], bool]:
        """A quick test of a row by its value."""
        passed, codes = [fits(value) for value in self.values], self.codes
        return lambda row: passed[codes[row]]

    def rows(self, values: set[int]) -> list[int]:
        passed = bytearray(len(self.values))
        for value in values:
            passed[value] = 1
        return [row for row, code in enumerate(self.codes) if passed[code]]

    @cached_property
    def _text(self) -> tuple[str, array[int]]:
        """Every spelling on its own line, and where each line starts."""
        lines = []
        for name in self.values:
            words, cut = _spelled(name), ""
            if len(name) >= self._width - 1:
                # A name that ends one letter early was cut at a space, so its last word is whole.
                words, cut = (words[:-1] or words if len(name) >= self._width else words), "~"
            lines.append(f" {' '.join(words)} {cut}\n")
        return "".join(lines), array("I", accumulate(map(len, lines), initial=0))

    def find(self, typed: str, *, exact: bool = False) -> set[int]:
        """Values that hold the typed name, or else all of its words in any order."""
        text, starts = self._text
        words = _spelled(typed)
        if not words:
            raise InvalidOptions("A name needs at least one letter or number")

        def matching(pattern: str) -> set[int]:
            found = re.finditer(pattern, text, re.MULTILINE)
            return {bisect_right(starts, match.start()) - 1 for match in found}

        if exact:
            return matching(f"^{_name_pattern(words)}$")
        together = matching(_name_pattern(words))
        if together or len(words) == 1:
            return together
        return set.intersection(*(matching(_name_pattern([word])) for word in words))

    def near(self, typed: str) -> list[str]:
        """Published words that look like a typed one and are far more common than it."""
        known = Counter(self._text[0].split())
        return [
            close
            for word in _spelled(typed)
            if len(word) > 3
            for close in get_close_matches(word, known, 3, 0.8)
            if known[close] > 10 * known[word]
        ]


@dataclass(frozen=True, slots=True)
class _Block:
    """Where unpacking can start again, and what the block before it left over."""

    state: Any
    packed: memoryview
    carried: bytes
    first_row: int


# Every row starts with a filing number, which starts with the year. Text can hold line breaks.
_ROW_START = b'\n"20'


def _rows_in(text: bytes) -> list[str]:
    if not text:
        return []
    if not text.startswith(_ROW_START[1:]):
        raise UpstreamError(f"{_AGENCY} changed the layout of its Form 5500 files")
    parts = text.decode("utf-8", "replace").split(_ROW_START.decode())
    return [parts[0], *(f'"20{part}' for part in parts[1:])]


class _Table:
    """One published file, still packed, that gives back any of its rows."""

    def __init__(
        self, name: str, file: BulkFile, filings: dict[str, int] | None, *, index: bool
    ) -> None:
        self.name, self.url = name, file.source_url
        self._blocks: list[_Block] = []
        self._columns: dict[str | tuple[str, ...], _Column] = {}
        info, packed = self._member(file.content)
        main = filings is None
        self.filings: dict[str, int] = {} if filings is None else filings
        # The filing of each row, by its number in the main file.
        self.filing_of = array("i")
        unknown = crc = size = 0
        unpack, carried = zlib.decompressobj(-15), b""
        self.header: list[str] = []
        try:
            for start in range(0, len(packed), _PIECE):
                piece = packed[start : start + _PIECE]
                state = unpack.copy()
                text = unpack.decompress(piece)
                crc, size = zlib.crc32(text, crc), size + len(text)
                if size > _MAX_UNPACKED:
                    raise UpstreamError(f"{file.source_url} is too large to unpack")
                last = start + _PIECE >= len(packed)
                self._blocks.append(_Block(state, piece, carried, len(self.filing_of)))
                rows, carried = self._cut(carried + text, last)
                if index:
                    self._add(rows)
                for row in rows:
                    if main:
                        self.filings.setdefault(row[1:31], len(self.filings))
                    number = self.filings.get(row[1:31], -1)
                    unknown += number < 0
                    self.filing_of.append(number)
        except zlib.error as error:
            raise UpstreamError(f"{file.source_url} is damaged") from error
        if crc != info.CRC or not self.header:
            raise UpstreamError(f"{file.source_url} is damaged or cut short")
        self._close()
        if main and not self.filings:
            raise UpstreamError(f"{file.source_url} has no filings")
        if unknown > len(self.filing_of) // 100:
            raise UpstreamError(f"{_AGENCY} is replacing its files. Try again in an hour.")
        order = sorted(range(len(self.filing_of)), key=self.filing_of.__getitem__)
        self._order = array("I", order)
        self._sorted = array("i", map(self.filing_of.__getitem__, order))

    @staticmethod
    def _member(content: bytes) -> tuple[zipfile.ZipInfo, memoryview]:
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                info = next(i for i in archive.infolist() if i.filename.lower().endswith(".csv"))
        except (zipfile.BadZipFile, StopIteration) as error:
            raise UpstreamError(f"{_AGENCY} sent a file that is not a ZIP with a CSV") from error
        if info.compress_type != zipfile.ZIP_DEFLATED:
            raise UpstreamError(f"{_AGENCY} changed how its ZIP files are packed")
        head = content[info.header_offset : info.header_offset + 30]
        start = (
            info.header_offset
            + 30
            + sum(int.from_bytes(head[i : i + 2], "little") for i in (26, 28))
        )
        return info, memoryview(content)[start : start + info.compress_size]

    def _cut(self, text: bytes, last: bool) -> tuple[list[str], bytes]:
        """Whole rows, and the start of a row that goes on in the next block."""
        if not self.header:
            head, _, text = text.partition(b"\n")
            self.header = next(csv.reader([head.decode("utf-8-sig").strip()]), [])
            indexed = [_columns(each) for each in _INDEXED.get(self.name, ())]
            needed = {"ACK_ID", *_NEEDED[self.name], *(c for each in indexed for c in each)}
            if missing := sorted(needed - set(self.header)):
                raise UpstreamError(f"{self.url} no longer has these columns: {missing}")
        elif text.startswith(b"ACK_ID"):  # The first block, read again.
            text = text.partition(b"\n")[2]
        end = len(text) if last else text.rfind(_ROW_START) + 1
        return _rows_in(text[:end]), text[end:]

    def _block(self, number: int) -> list[str]:
        block = self._blocks[number]
        text = block.carried + block.state.copy().decompress(block.packed)
        return self._cut(text, number == len(self._blocks) - 1)[0]

    def _parsed(self, lines: list[str]) -> list[list[str]]:
        rows = list(csv.reader(lines))
        if set(map(len, rows)) - {len(self.header)}:
            raise UpstreamError(f"{self.url} has a row with missing columns")
        return rows

    def _add(self, lines: list[str]) -> None:
        """Keep the columns that searches need."""
        if not self._columns:
            self._columns = {
                each: _Column(
                    [self.header.index(column) for column in _columns(each)],
                    _LONG_NAME if each in _LONG_NAMES else _SHORT_NAME,
                )
                for each in _INDEXED[self.name]
            }
        rows = self._parsed(lines)
        for column in self._columns.values():
            column.add(rows)

    def _close(self) -> None:
        for column in self._columns.values():
            column.close()

    def index(self) -> _Table:
        """Make a table searchable that was only unpacked before."""
        if not self._columns:
            for number in range(len(self._blocks)):
                self._add(self._block(number))
            self._close()
        return self

    def __getitem__(self, name: str | tuple[str, ...]) -> _Column:
        return self._columns[name]

    def of(self, filing: int) -> list[int]:
        """The rows of one filing, in file order."""
        first, last = bisect_left(self._sorted, filing), bisect_right(self._sorted, filing)
        return self._order[first:last].tolist()

    def read(self, rows: Iterable[int]) -> dict[int, Row]:
        """The full rows with these numbers."""
        starts = [block.first_row for block in self._blocks]
        by_block: defaultdict[int, list[int]] = defaultdict(list)
        for row in sorted(set(rows)):
            by_block[bisect_right(starts, row) - 1].append(row)
        found: dict[int, Row] = {}
        for number, held in by_block.items():
            lines = self._block(number)
            cells = self._parsed([lines[row - starts[number]] for row in held])
            found |= {
                row: dict(zip(self.header, c, strict=True))
                for row, c in zip(held, cells, strict=True)
            }
        return found

    def grouped(self, filings: Iterable[int]) -> defaultdict[int, list[Row]]:
        """The full rows of each of these filings."""
        rows = self.read(row for filing in filings for row in self.of(filing))
        out: defaultdict[int, list[Row]] = defaultdict(list)
        for number, row in sorted(rows.items()):
            out[self.filing_of[number]].append(row)
        return out


@dataclass(slots=True)
class _Found:
    """The rows of one filing that fit a question."""

    contracts: set[int] = field(default_factory=set)
    brokers: set[int] = field(default_factory=set)
    paid: set[int] = field(default_factory=set)
    disclosed: bool = False
    audits: bool = False


def _number(text: str) -> int | float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def _value(column: str, text: str) -> JsonValue:
    text = " ".join(text.split())
    if column.endswith(("_AMT", "_CNT")):
        return _number(text)
    if column.endswith("_IND"):
        return {"1": True, "2": False, "0": False}.get(text)
    if column.endswith("_EIN") and re.fullmatch(r"\d{9}", text):
        return f"{text[:2]}-{text[2:]}"
    if "PHONE" in column and re.fullmatch(r"\d{10}", text):
        return f"{text[:3]}-{text[3:6]}-{text[6:]}"
    return text or None


def _facts(row: Row, fields: dict[str, str], *, zeros: bool = True) -> Facts:
    """The published fields that are filled in. Older years lack some columns."""
    values = {name: _value(column, row.get(column, "")) for column, name in fields.items()}
    return {k: v for k, v in values.items() if v is not None and (zeros or v != 0)}


def _address(row: Row, prefix: str) -> str | None:
    parts = [
        text.strip()
        for column, text in row.items()
        if column.startswith(prefix)
        and re.search(r"_US_|FOREIGN|FORGN", column)
        and text.strip()
        and "PHONE" not in column
    ]
    text = re.sub(r"\b(\d{5})(\d{4})$", r"\1-\2", ", ".join(parts))
    return re.sub(r", ([A-Z]{2}), (?=\d{5}(?:-\d{4})?$)", r", \1 ", text) or None


def _maybe_person(name: str) -> bool:
    text = _letters(name)
    words = re.findall(r"[A-Z0-9]+", text)
    return (
        2 <= len(words) <= 4
        and not re.search(r"[&+]| AND ", text)  # Two names make a firm.
        and all(word.isalpha() for word in words)
        and max(map(len, words)) > 1
        and _COMPANY_WORDS.isdisjoint(words)
        and not _KNOWN_FIRMS.match(" ".join(words))
    )


def _renewal_month(policy_end: str) -> int | None:
    """The month of the day after the policy year ends."""
    try:
        return (date.fromisoformat(policy_end) + timedelta(days=1)).month
    except (ValueError, OverflowError):
        return None


@lru_cache(maxsize=1)
def _industry_names() -> dict[str, str]:
    path = resources.files("pergamon.data").joinpath("benefit_providers_industries.json")
    return cast("dict[str, str]", json.loads(path.read_text(encoding="utf-8")))


def _codes_of(industry: str) -> tuple[str, ...]:
    words = [w for w in _spelled(industry) if w not in ("BUSINESS", "FIRM", "INDUSTRY", "SECTOR")]
    return _SECTORS.get(" ".join(words)) or _industry_codes(industry)[0]


def _in_industry(codes: tuple[str, ...]) -> Callable[[str], bool]:
    """Form 5500 groups some industries. Its 238100 holds every code that starts with 2381."""
    codes = (
        *codes,
        *(own for start, own in _OWN_CODES.items() if any(c[:5] == start for c in codes)),
    )

    def fits(code: str) -> bool:
        group = code.rstrip("0")
        return code.startswith(codes) or (
            len(group) > 1 and any(wanted.startswith(group) for wanted in codes)
        )

    return fits


def _sum(rows: Iterable[Facts], *keys: str) -> float | int:
    return sum(cast("float", row.get(key) or 0) for row in rows for key in keys)


def _premiums(contract: Facts) -> float | int:
    """Two parts of a contract can be reported apart. Some employers give one amount twice."""
    parts = {_sum([contract], key) for key in ("premiums_paid", "premiums_earned")}
    return sum(parts)


def _pay(vendor: Facts) -> float | int:
    return _sum([vendor], "direct_pay", "indirect_pay")


def _firm(row: Row, prefix: str, fields: dict[str, str]) -> Facts:
    """A vendor with its address, and a label when it may be a person."""
    facts = _facts(row, fields)
    if address := _address(row, prefix):
        facts["address"] = address
    name = facts.get("name")
    return {**facts, "label": _PERSONAL} if name and _maybe_person(str(name)) else facts


def _services(codes: Iterable[str]) -> list[JsonValue]:
    return [f"{code} {_SERVICES.get(code, '')}".strip() for code in codes]


def _indirect(row: Row, codes: list[str]) -> Facts:
    facts = _firm(row, "PROV", _INDIRECT_FIELDS)
    if codes:
        facts["services"] = _services(codes)
    if "address" in facts:
        facts["paid_by_address"] = facts.pop("address")
    return facts


def _contract(row: Row, brokers: list[Row]) -> Facts:
    facts = _facts(row, _CONTRACT_FIELDS) | _facts(row, _CONTRACT_AMOUNTS, zeros=False)
    benefits = [name for column, name in _BENEFITS.items() if row[column] == "1"]
    facts["benefits"] = [*(benefits or ["retirement contract"])]
    if month := _renewal_month(row["INS_POLICY_TO_DATE"]):
        facts["renewal_month"] = calendar.month_name[month]
    if row.get("INS_FAIL_PROVIDE_INFO_IND") == "1":
        facts["insurer_withheld"] = row["INS_FAIL_PROVIDE_INFO_TEXT"] or "Not said"
    facts["brokers"] = [_broker(broker) for broker in brokers]
    return facts


def _broker(row: Row) -> Facts:
    facts = _firm(row, "INS_BROKER", _BROKER_FIELDS)
    if kind := _BROKER_TYPES.get(row["INS_BROKER_CODE"]):
        facts["type"] = kind
    return facts


def _roles(codes: Iterable[str]) -> list[str]:
    held = set(codes)
    return [role for role, wanted in _ROLES.items() if wanted & held]


def _vendor(row: Row, codes: list[str]) -> Facts:
    facts = _firm(row, "PROV", _VENDOR_FIELDS)
    facts["roles"] = [*_roles(codes)]
    facts["services"] = _services(codes)
    return facts


def _is_employee(row: Row, codes: Iterable[str]) -> bool:
    """Whether a paid person works for the plan. Many firms have these marks by mistake."""
    name, relation = _letters(row["PROVIDER_OTHER_NAME"]), row["PROVIDER_OTHER_RELATION"].strip()
    if _EMPLOYEES.isdisjoint(codes) and not relation.startswith("EMPLOYEE"):
        return False
    if _maybe_person(name) or _NUMBERED.fullmatch(name):
        return True
    # Some plans list job titles, such as Pension Analyst 2.
    return relation in ("EMPLOYEE", "EMPLOYEES") and not _FIRM_ENDING.search(name)


def _plan(row: Row, *, full: bool = False) -> Facts:
    facts = _facts(row, _PLAN_FIELDS)
    code = row["BUSINESS_CODE"]
    if industry := _industry_names().get(code):
        facts["industry"] = industry
    if address := _address(row, "SPONS_DFE_MAIL"):
        facts["address"] = address
    if (other := _address(row, "SPONS_DFE_LOC")) and other != address:
        facts["location"] = other
    facts.setdefault("state", row["SPONS_DFE_LOC_US_STATE"] or None)
    held = re.findall("..", row["TYPE_PENSION_BNFT_CODE"] + row["TYPE_WELFARE_BNFT_CODE"])
    kinds = dict.fromkeys(
        _PLAN_TYPES.get(c) or ("defined benefit pension" if c[0] == "1" else "") for c in held
    )
    facts["plan_types"] = [kind for kind in kinds if kind]
    facts["plan_run_by"] = _PLAN_ENTITIES.get(row["TYPE_PLAN_ENTITY_CD"])
    if start := row[_START]:
        facts["plan_year"] = int(start[:4])
    facts["benefits_paid_from"] = [n for column, n in _PAID_FROM.items() if row.get(column) == "1"]
    facts |= {name: True for column, name in _PLAN_MARKS.items() if row.get(column) == "1"}
    for key, columns in _SIGNERS.items():
        if name := next((row[c].strip() for c in columns if row.get(c, "").strip()), None):
            facts |= {key: name, "signer_label": _SIGNER_LABEL}
    if full:
        # Some filings leave the total blank and give only the part without survivors.
        facts |= _facts(row, {"SUBTL_ACT_RTD_SEP_CNT": "participants_at_end"})
        facts |= _facts(row, _MORE_PLAN_FIELDS)
        if admin := _address(row, "ADMIN_"):
            facts["administrator_address"] = admin
    for key in ("employer", "care_of", "administrator"):
        if _maybe_person(str(facts.get(key, ""))):
            facts[f"{key}_label"] = _PERSONAL
    return facts


class _Year:
    """The files of one plan year, each read when a question first needs it."""

    def __init__(self, year: int, settings: Settings, http: HttpGateway) -> None:
        self.year, self._settings, self._http = year, settings, http
        self._memory = Memory()

    async def _load(self, name: str, index: bool) -> _Table:
        async def build() -> _Table:
            reading = read_file(
                self._http,
                self._settings,
                provider=_AGENCY,
                url=_file_url(self.year, name),
                allowed_hosts=(HOST,),
                max_bytes=_MAX_FILE_BYTES,
            )
            if name == _MAIN:
                return await asyncio.to_thread(_Table, name, await reading, None, index=True)
            # The main file numbers the filings, so both are read at once and it is unpacked first.
            file, main = await asyncio.gather(reading, self._load(_MAIN, True))
            return await asyncio.to_thread(_Table, name, file, main.filings, index=index)

        return await self._memory.remember(name, build)

    async def tables(self, *names: str, index: bool = False) -> list[_Table]:
        async def one(name: str) -> _Table:
            searched = index and name in _INDEXED
            table = await self._load(name, searched)
            if not searched:
                return table
            # Two questions that arrive together must not index the same table twice.
            return await self._memory.remember(
                f"index {name}", lambda: asyncio.to_thread(table.index)
            )

        return list(await asyncio.gather(*map(one, names)))


class BenefitProvidersAdapter(SourceAdapter):
    provider_id = "form5500-services"
    discovery_hosts = (HOST,)

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings, self._http = settings, http
        self._years: OrderedDict[int, _Year] = OrderedDict()
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Form 5500 benefit brokers, insurers and plan vendors",
            description=(
                "Who a US employer uses for benefits, from its yearly Form 5500. Names the "
                "benefits broker, health and life insurers, 401(k) recordkeeper, investment "
                "adviser and plan auditor, with what they were paid and when policies renew."
            ),
            homepage=f"https://{HOST}/",
            license="U.S. Government Works, https://www.usa.gov/publicdomain/label/1.0/",
            attribution="U.S. Department of Labor, Form 5500 datasets",
            capabilities=(
                CapabilityDescriptor(
                    id="plans.vendors",
                    summary=(
                        "Who is this company's benefits broker, health insurer, 401(k) "
                        "recordkeeper, investment adviser or plan auditor, what are they paid and "
                        "when does the policy renew?"
                    ),
                    input_model=PlanVendors,
                ),
                CapabilityDescriptor(
                    id="vendors.clients",
                    summary=(
                        "Which employers use this benefits broker, insurer, 401(k) recordkeeper, "
                        "adviser or auditor? Filter its clients by state, city, size, industry "
                        "and renewal month."
                    ),
                    input_model=VendorClients,
                ),
                CapabilityDescriptor(
                    id="renewals.search",
                    summary=(
                        "Which employers renew their health, dental, life or disability insurance "
                        "in a given month, by state, size and industry, and who is their insurer "
                        "and broker now?"
                    ),
                    input_model=RenewalSearch,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"plans.vendors", "vendors.clients", "renewals.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        try:
            if isinstance(options, PlanVendors):
                return await self._vendors(options)
            return await self._market(cast("VendorClients | RenewalSearch", options))
        finally:
            free_memory()

    def _year(self, year: int) -> _Year:
        """Keep the last two years that were asked for."""
        if year not in self._years:
            self._years[year] = _Year(year, self._settings, self._http)
            while len(self._years) > _YEARS_KEPT:
                self._years.popitem(last=False)
        self._years.move_to_end(year)
        return self._years[year]

    async def _main(self, year: int) -> _Table:
        try:
            return (await self._year(year).tables(_MAIN, index=True))[0]
        except UpstreamRejected as error:
            if error.upstream_status == 404:
                newest = _newest_year()
                # Only the publisher can be at fault for a year that is read without being asked.
                if year in (newest, newest - 1):
                    raise UpstreamError(
                        f"{_AGENCY} gave no files for plan year {year}, which should be there. Try "
                        f"again later, or set plan_year to {newest if year < newest else year - 1}"
                    ) from error
                raise InvalidOptions(
                    f"{_AGENCY} has no files for plan year {year}. Try {_newest_year()}"
                ) from error
            raise

    async def _vendors(self, options: PlanVendors) -> AdapterResult:
        newest = options.plan_year or _newest_year()
        # A plan whose year starts late, or that files late, is only in the year before.
        years = (newest,) if options.plan_year else (newest, newest - 1)
        mains = dict(zip(years, await asyncio.gather(*map(self._main, years)), strict=True))
        found, larger, notes = await asyncio.to_thread(self._pick, mains, options)
        shown = found[options.offset : options.offset + options.limit]
        used = [main.url for main in mains.values()]
        by_filing: dict[_Filing, tuple[Facts, list[Facts]]] = {}
        cut: Counter[str] = Counter()
        needed = [year for year in years if any(held == year for held, _ in shown)]
        schedules = await asyncio.gather(*(self._year(y).tables(*_SCHEDULES) for y in needed))
        for year, tables in zip(needed, schedules, strict=True):
            rows = [row for held, row in shown if held == year]
            read = await asyncio.to_thread(
                self._plans, mains[year], tables, rows, options.rows_per_plan, cut
            )
            by_filing |= {(year, row): plan for row, plan in read.items()}
            used += [table.url for table in tables]
        read_plans = [by_filing[filing] for filing in shown]
        plans = [plan for plan, _ in read_plans]
        # A plan that ended soon after can have two filings. Its vendors count once.
        once = {(p["ein"], p["plan_number"]): held for p, held in reversed(read_plans)}
        vendors = _summary([vendor for held in once.values() for vendor in held])
        if cut["rows"]:
            notes.append(
                f"Some lists stop at {options.rows_per_plan} rows. Each _total counts them all. "
                "Raise rows_per_plan for the rest."
            )
        if cut["employees"]:
            notes.append(f"{cut['employees']:,} paid employees of the plan are left out.")
        if plans and not vendors:
            notes.append("These filings name no vendor, which is common for small plans.")
        if found and not shown:
            notes.append(f"offset is past the last of {len(found):,} plans.")
        end = options.offset + len(shown)
        if end < len(found) and shown:
            notes.append(f"{len(found) - end:,} more plans fit. Set offset to {end} for them.")
        data: Facts = {
            "plan_year": max((year for year, _ in found), default=None),
            "vendors": vendors,
            "plans": [*plans],
            "count": len(plans),
            "total": len(found),
            "note": " ".join([*notes, _SUMMARY_NOTE, _SOURCE_NOTE, _PAID_NOTE, _RENEWAL_NOTE]),
        }
        if larger:
            data["larger_employers"] = [*larger]
        links = [mains[year].url for year, _ in shown]
        return self._result(data, plans, links, used, len(found), end)

    @staticmethod
    def _pick(
        mains: dict[int, _Table], options: PlanVendors
    ) -> tuple[list[_Filing], list[Facts], list[str]]:
        """Filings of the company, the largest plan first, and larger or close names."""
        who = options.employer or f"EIN {options.ein}"
        ein = (options.ein or "").replace("-", "")
        exact: list[_Filing] = []
        wider: list[_Filing] = []
        late = [0, 0]
        for year, main in mains.items():
            fits = main[_STATE].test(lambda v: not options.state or options.state in v)
            current = _of_year(main, year)
            if ein:
                held = main["SPONS_DFE_EIN"].test(lambda v: v == ein)
                sets = {row for row in range(len(main.filing_of)) if held(row)}, set[int]()
            else:
                columns = main["SPONSOR_DFE_NAME"], main["SPONS_DFE_DBA_NAME"]
                whole, part = (
                    {row for column in columns for row in column.rows(column.find(who, exact=how))}
                    for how in (True, False)
                )
                sets = whole, part - whole
            for number, kept in enumerate((exact, wider)):
                rows = [row for row in sets[number] if fits(row)]
                kept += [(year, row) for row in rows if current(row)]
                late[number] += sum(not current(row) for row in rows)

        def cell(filing: _Filing, column: str) -> str:
            return str(mains[filing[0]][column][filing[1]])

        def people(filing: _Filing) -> int:
            return _people(mains[filing[0]][_PEOPLE][filing[1]])

        found = exact or wider
        found.sort(key=lambda filing: (-people(filing), filing[1]))
        plan = {f: (cell(f, "SPONS_DFE_EIN"), cell(f, "SPONS_DFE_PN")) for f in found}
        newest = max(mains)
        known = {plan[f] for f in found if f[0] == newest}
        found = [f for f in found if f[0] == newest or plan[f] not in known]

        notes, larger = [], dict[str, Facts]()
        if exact:
            most = people(found[0])
            for f in sorted(wider, key=people, reverse=True):
                name = cell(f, "SPONSOR_DFE_NAME")
                if people(f) > most and _joined(name).startswith(_joined(who)):
                    tax_number = _value("SPONS_DFE_EIN", cell(f, "SPONS_DFE_EIN"))
                    larger.setdefault(
                        str(tax_number),
                        {"name": name, "ein": tax_number, "active_participants": people(f)},
                    )
        named = [
            f"{e['name']}, EIN {e['ein']}, {e['active_participants']:,} people"
            for e in [*larger.values()][:3]
        ]
        if named:
            notes.append(
                f"Larger employers start with this name and are not in this answer: "
                f"{'. '.join(named)}. Set ein for one of them."
            )
        read = " and ".join(str(year) for year in mains)
        years = f"Plan years {read} were" if len(mains) > 1 else f"Plan year {read} was"
        size = " and ".join(f"{len(main.filings):,}" for main in mains.values())
        notes.append(f"{years} read, with {size} filings.")
        if not found:
            place = f" in {options.state}" if options.state else ""
            notes.append(f"None of them names {who}{place}.")
        if older := sum(year != newest for year, _ in found):
            notes.append(f"Plans found only in the {newest - 1} files: {older:,}.")
        if newest >= _newest_year():
            notes.append(_not_due(newest))
            if options.plan_year:
                notes.append(f"Set plan_year to {newest - 1} for those.")
        if left_out := late[0] + (0 if exact else late[1]):
            notes.append(f"{left_out:,} late filings for older plan years are left out.")
        close = Counter(cell(f, "SPONSOR_DFE_NAME") for f in wider)
        listed = ", ".join(name for name, _ in close.most_common(8))
        if exact and close:
            notes.append(f"Other employers with these words in the name: {listed}.")
        elif close:
            notes.append(f"No employer is listed as exactly {who}. These hold the words.")
        elif not found and options.employer:
            notes += _hint(who, mains[newest]["SPONSOR_DFE_NAME"])
        if (employers := len({plan[f][0] for f in found})) > 1:
            notes.append(
                f"These plans belong to {employers:,} employer tax numbers. Check the address, or "
                "set ein or state."
            )
        return found, [*larger.values()][:3], notes

    @staticmethod
    def _plans(
        main: _Table, tables: list[_Table], shown: list[int], most: int, cut: Counter[str]
    ) -> dict[int, tuple[Facts, list[Facts]]]:
        """Each plan with its lists, and every vendor that it names."""
        held = {table.name: table.grouped(shown) for table in tables}
        plans: dict[int, tuple[Facts, list[Facts]]] = {}
        for filing, row in main.read(shown).items():
            brokers = _by_form(held[_BROKERS][filing])
            codes = _by_row(held[_CODES][filing])
            why = _by_row(held[_INDIRECT_CODES][filing])
            paid = [
                _vendor(r, codes[r["ROW_ORDER"]])
                for r in held[_PAID][filing]
                if not _is_employee(r, codes[r["ROW_ORDER"]])
            ]
            cut["employees"] += len(held[_PAID][filing]) - len(paid)
            contracts = [_contract(r, brokers[r["FORM_ID"]]) for r in held[_INSURANCE][filing]]
            lists = {
                "insurance": sorted(contracts, key=_premiums, reverse=True),
                "paid_vendors": sorted(paid, key=_pay, reverse=True),
                "indirect_payments": [
                    _indirect(r, why[r["ROW_ORDER"]]) for r in held[_INDIRECT][filing]
                ],
                "vendors_that_disclosed_indirect_pay": [
                    _firm(r, "PROV", _DISCLOSED_FIELDS) for r in held[_DISCLOSED][filing]
                ],
                "vendors_that_withheld_pay_details": [
                    facts
                    for r in held[_WITHHELD][filing]
                    if (facts := _firm(r, "PROVIDER_FAIL", _WITHHELD_FIELDS))
                ],
                "replaced_auditors_and_actuaries": [
                    _firm(r, "PROVIDER_TERM", _REPLACED_FIELDS) for r in held[_REPLACED][filing]
                ],
            }
            plan = _plan(row, full=True) | _finances(held[_FINANCES][filing])
            schedule_c = (_PAID, _INDIRECT, _DISCLOSED, _WITHHELD, _REPLACED)
            if row.get("SCH_C_ATTACHED_IND") == "0" and not any(
                held[name][filing] for name in schedule_c
            ):
                plan["no_vendor_schedule"] = "The filing says it has no Schedule C."
            for name, items in lists.items():
                if items:
                    plan[name] = [*items[:most]]
                    plan[f"{name}_total"] = len(items)
                    cut["rows"] += len(items) > most
            plans[filing] = plan, _named_vendors(plan, contracts, paid)
        return plans

    async def _market(self, options: VendorClients | RenewalSearch) -> AdapterResult:
        # Only the year before has most plans that renew in another month than January.
        early = options.plan_year is None and options.renewal_month not in (None, 1)
        year = options.plan_year or _newest_year() - early
        main = await self._main(year)
        names = [_INSURANCE, _BROKERS, _CODES]
        role = options.role if isinstance(options, VendorClients) else "insurer"
        insurance_only = role == "insurer" or options.benefit or options.renewal_month
        if insurance_only:
            names = [_INSURANCE, _BROKERS]
        else:
            names += [_PAID, _DISCLOSED, _FINANCES]
        tables = {t.name: t for t in await self._year(year).tables(*names, index=True)}
        data, plans, total = await asyncio.to_thread(self._clients, main, tables, options, year)
        end = options.offset + len(plans)
        data["plan_year"] = year
        used = [main.url, *(t.url for t in tables.values())]
        return self._result(data, plans, [main.url] * len(plans), used, total, end)

    def _clients(
        self,
        main: _Table,
        tables: dict[str, _Table],
        options: VendorClients | RenewalSearch,
        year: int,
    ) -> tuple[Facts, list[Facts], int]:
        notes = [f"Plan year {year} was read, with {len(main.filings):,} filings."]
        newest = _newest_year()
        if year >= newest:
            notes.append(f"{_not_due(year)} Set plan_year to {year - 1} for those.")
        elif not options.plan_year:
            notes.append(f"{_not_due(newest)} Set plan_year to {newest} for those that have filed.")
        matched: Counter[str] = Counter()
        if isinstance(options, VendorClients):
            found = self._named(tables, options, matched, notes)
            role = f" as {options.role.replace('_', ' ')}" if options.role else ""
            looked_for = options.vendor + role
        else:
            found, looked_for = self._policies(tables, options), "insurance"
        tests = self._tests(main, options, renewals=isinstance(options, RenewalSearch))
        tests.append((f"plan year {year} and not an older one", _of_year(main, year)))
        fits, left = [*found], [len(found)]
        for _, test in tests:
            fits = [row for row in fits if test(row)]
            left.append(len(fits))
        if late := left[-2] - left[-1]:
            notes.append(f"{late:,} late filings for older plan years are left out.")
        if options.industry:
            codes = _codes_of(options.industry)
            more = f" and {len(codes) - _MAX_NAMES} more" if len(codes) > _MAX_NAMES else ""
            notes.append(
                f"{options.industry} was read as NAICS {', '.join(codes[:_MAX_NAMES])}{more}. "
                "Set naics for a wider or narrower group."
            )
        if not fits:
            notes.append(f"No plan fits. {left[0]:,} plans name {looked_for}.")
            notes += [
                f"Of those, {count:,} fit {label}."
                for (label, _), count in zip(tests, left[1:], strict=True)
                if left[0]
            ]
        people = main[_PEOPLE]
        sign = 1 if options.sort == "smallest" else -1
        fits.sort(key=lambda row: (sign * _people(people[row]), row))
        shown = fits[options.offset : options.offset + options.limit]
        if fits and not shown:
            notes.append(f"offset is past the last of {len(fits):,} plans.")
        states = Counter(next(filter(None, main[_STATE][row]), "unknown") for row in fits)
        plans = self._client_rows(main, tables, shown, found)
        data: Facts = {
            "plans": [*plans],
            "count": len(plans),
            "total": len(fits),
            "employers": len({main["SPONS_DFE_EIN"][row] for row in fits}),
            "plans_by_state": {state: number for state, number in states.most_common(10)},
        }
        if matched:
            data["names_matched"] = {name: n for name, n in matched.most_common(_MAX_NAMES)}
            if len(matched) > _MAX_NAMES:
                notes.append(f"{len(matched) - _MAX_NAMES:,} more spellings matched.")
            notes.append(
                "names_matched counts the rows for each published name in every state. Type more "
                "of the name if it holds another firm."
            )
        notes += [_SOURCE_NOTE, _RENEWAL_NOTE]
        if _PAID in tables:
            notes.append(_PAID_NOTE)
        data["note"] = " ".join(notes)
        return data, plans, len(fits)

    @staticmethod
    def _tests(
        main: _Table, options: _Market, *, renewals: bool
    ) -> list[tuple[str, Callable[[int], bool]]]:
        """The asked filters on the employer and plan."""
        kinds = main["TYPE_PLAN_ENTITY_CD"].test(lambda v: v != _POOLED)
        tests = [("an employer plan and not a pooled account", kinds)]
        if renewals:
            going = main["FINAL_FILING_IND"].test(lambda v: v != "1")
            tests.append(("a plan that has not ended", going))
        if options.state:
            tests.append(
                (f"state {options.state}", main[_STATE].test(lambda v: options.state in v))
            )
        if options.city:
            city = _joined(options.city)
            tests.append(
                (
                    f"city {options.city}",
                    main["SPONS_DFE_MAIL_US_CITY"].test(lambda v: _joined(v) == city),
                )
            )
        low, high = options.min_people or 0, options.max_people
        if low or high is not None:
            top = float("inf") if high is None else high
            label = f"{low:,} people or more" if high is None else f"{low:,} to {high:,} people"
            tests.append((label, main[_PEOPLE].test(lambda v: low <= _people(v) <= top)))
        if options.naics:
            tests.append(
                (
                    f"naics {options.naics}",
                    main["BUSINESS_CODE"].test(_in_industry((options.naics,))),
                )
            )
        if options.industry:
            codes = _codes_of(options.industry)
            if not codes:
                raise InvalidOptions(
                    f"{options.industry} is not a known kind of business. Set naics to a code"
                )
            tests.append(
                (f"industry {options.industry}", main["BUSINESS_CODE"].test(_in_industry(codes)))
            )
        return tests

    @staticmethod
    def _wanted(insurance: _Table, options: _Market) -> Callable[[int], bool]:
        """Whether a contract has the asked benefit and renewal month."""
        month, benefit = options.renewal_month, options.benefit
        place = list(_BENEFITS.values()).index(benefit) if benefit else 0
        renews = insurance["INS_POLICY_TO_DATE"].test(
            lambda v: not month or _renewal_month(v) == month
        )
        covers = insurance[_FLAGS].test(lambda v: not benefit or v[place] == "1")
        return lambda row: renews(row) and covers(row)

    def _policies(self, tables: dict[str, _Table], options: _Market) -> dict[int, _Found]:
        insurance = tables[_INSURANCE]
        wanted = self._wanted(insurance, options)
        # A retirement contract ticks no benefit and does not renew like insurance.
        ticked = insurance[_FLAGS].test(lambda v: "1" in v)
        found: defaultdict[int, _Found] = defaultdict(_Found)
        for row, filing in enumerate(insurance.filing_of):
            if filing >= 0 and ticked(row) and wanted(row):
                found[filing].contracts.add(row)
        return found

    def _named(
        self,
        tables: dict[str, _Table],
        options: VendorClients,
        matched: Counter[str],
        notes: list[str],
    ) -> dict[int, _Found]:
        """The filings that name the vendor, with notes on other names to try."""
        others = _other_names(options.vendor)
        notes += [f"{other} was looked up as well." for other in others]
        found, more = self._hits(tables, options, [options.vendor, *others], matched)
        if more:
            notes.append(
                f"{more:,} more plan rows name it only as a firm that disclosed indirect pay, "
                "with no role. Leave out role to see them."
            )
        if _PAID not in tables and options.role is None:
            notes.append("Only insurers and brokers have a benefit or renewal month.")
        if len(found) < _MANY:
            for short in _shorter_names(options.vendor):
                names = [short, *_other_names(short)]
                count = len(self._hits(tables, options, names, Counter())[0])
                if count > 10 * len(found):
                    notes.append(
                        f"{short} alone matches {count:,} plans before other filters. Set vendor "
                        f"to {short} if that is the same firm."
                    )
                    break
        if len(found) < _FEW:
            searched = (_INSURANCE, "INS_CARRIER_NAME"), (_BROKERS, "INS_BROKER_NAME")
            notes += _hint(options.vendor, *(tables[t][column] for t, column in searched))
        return found

    def _hits(
        self,
        tables: dict[str, _Table],
        options: VendorClients,
        typed: list[str],
        matched: Counter[str],
    ) -> tuple[dict[int, _Found], int]:
        """Every row with one of the names in the asked role, and how many have no role."""
        role, more = options.role, 0
        found: defaultdict[int, _Found] = defaultdict(_Found)

        def rows(table: str, column: str) -> Iterator[tuple[int, int]]:
            held = tables[table]
            values = set().union(*(held[column].find(name) for name in typed))
            for row in held[column].rows(values):
                if held.filing_of[row] >= 0:
                    yield row, held.filing_of[row]

        insurance = tables[_INSURANCE]
        wanted = self._wanted(insurance, options)
        if role in (None, "insurer"):
            for row, filing in rows(_INSURANCE, "INS_CARRIER_NAME"):
                if wanted(row):
                    found[filing].contracts.add(row)
                    matched[insurance["INS_CARRIER_NAME"][row]] += 1
        if role in (None, "broker"):
            forms, brokers = insurance["FORM_ID"], tables[_BROKERS]
            for row, filing in rows(_BROKERS, "INS_BROKER_NAME"):
                form = brokers["FORM_ID"][row]
                if held := [c for c in insurance.of(filing) if forms[c] == form and wanted(c)]:
                    found[filing].contracts.update(held)
                    found[filing].brokers.add(row)
                    matched[brokers["INS_BROKER_NAME"][row]] += 1
        if _PAID in tables:
            paid = tables[_PAID]
            hits = dict(rows(_PAID, "PROVIDER_OTHER_NAME"))
            codes = tables[_CODES].grouped(set(hits.values()))
            full = paid.read(hits)
            by_row = {filing: _by_row(held) for filing, held in codes.items()}
            for row, filing in hits.items():
                held_codes = by_row[filing][full[row]["ROW_ORDER"]] if filing in by_row else []
                if _is_employee(full[row], held_codes):
                    continue
                if role is None or role in _roles(held_codes):
                    found[filing].paid.add(row)
                    matched[paid["PROVIDER_OTHER_NAME"][row]] += 1
            if role in (None, "auditor"):
                for row, filing in rows(_FINANCES, "ACCOUNTANT_FIRM_NAME"):
                    found[filing].audits = True
                    matched[tables[_FINANCES]["ACCOUNTANT_FIRM_NAME"][row]] += 1
            for row, filing in rows(_DISCLOSED, "PROVIDER_ELIGIBLE_NAME"):
                if role is None:
                    found[filing].disclosed = True
                    matched[tables[_DISCLOSED]["PROVIDER_ELIGIBLE_NAME"][row]] += 1
                elif filing not in found:
                    more += 1
        return found, more

    @staticmethod
    def _client_rows(
        main: _Table, tables: dict[str, _Table], shown: list[int], found: dict[int, _Found]
    ) -> list[Facts]:
        contracts = tables[_INSURANCE].read(r for f in shown for r in found[f].contracts)
        brokers = tables[_BROKERS].grouped(f for f in shown if found[f].contracts)
        paid = (
            tables[_PAID].read(r for f in shown for r in found[f].paid) if _PAID in tables else {}
        )
        named = tables[_BROKERS].read(r for f in shown for r in found[f].brokers)
        codes = tables[_CODES].grouped(f for f in shown if found[f].paid) if paid else {}
        audits = (
            tables[_FINANCES].grouped(f for f in shown if found[f].audits)
            if _FINANCES in tables
            else {}
        )
        rows = main.read(shown)
        plans = []
        for filing in shown:
            hit, plan = found[filing], _plan(rows[filing])
            by_form = _by_form(brokers[filing])
            policies = [
                _contract(contracts[r], by_form[contracts[r]["FORM_ID"]])
                for r in sorted(hit.contracts)
            ]
            if policies:
                plan["policies"] = [*policies[:_MAX_NAMES]]
                plan["policies_total"] = len(policies)
            if hit.brokers:
                own = [_broker(named[r]) for r in hit.brokers]
                plan["vendor_commissions"] = _sum(own, "commissions")
                plan["vendor_fees"] = _sum(own, "fees")
            if hit.paid:
                by_row = _by_row(codes[filing])
                plan["vendor_services"] = [
                    _vendor(paid[r], by_row[paid[r]["ROW_ORDER"]]) for r in sorted(hit.paid)
                ]
            if hit.audits:
                plan |= _finances(audits[filing])
            if hit.disclosed and not (hit.contracts or hit.paid or hit.audits):
                plan["vendor_role"] = "Listed only as a firm that disclosed indirect pay."
            plans.append(plan)
        return plans

    def _result(
        self,
        data: Facts,
        plans: list[Facts],
        links: list[str],
        used: list[str],
        total: int,
        end: int,
    ) -> AdapterResult:
        """One item for each plan. Its link is the file of the year that the plan is in."""
        items: list[Primitive] = []
        for plan, link in zip(plans, links, strict=True):
            place = ", ".join(str(plan[key]) for key in ("city", "state") if plan.get(key))
            items.append(
                Organization(
                    id=f"{self.provider_id}:plan:{plan['filing_id']}",
                    provider=self.provider_id,
                    title=f"{plan['employer']}, {plan['plan_name']}",
                    name=str(plan["employer"]),
                    industry=cast("str | None", plan.get("industry")),
                    location=place or None,
                    url=link,
                    identifiers={"ein": str(plan["ein"]), "filing_id": str(plan["filing_id"])},
                    attributes=plan,
                )
            )
        more = bool(plans) and end < total
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=used,
            page=Page(total=total, next_cursor=str(end) if more else None),
        )


def _people(counts: tuple[str, str]) -> int:
    """Active people at the end of the year, or everyone at the start when that is blank."""
    return int(next((n for text in counts if (n := _number(text)) is not None), 0))


def _hint(typed: str, *columns: _Column) -> list[str]:
    close = dict.fromkeys(word for column in columns for word in column.near(typed))
    return [f"Many published names have a close word: {', '.join(close)}."] if close else []


def _by_form(rows: Iterable[Row]) -> defaultdict[str, list[Row]]:
    """Broker rows of one filing by the contract they belong to."""
    out: defaultdict[str, list[Row]] = defaultdict(list)
    for row in rows:
        out[row["FORM_ID"]].append(row)
    return out


def _by_row(rows: Iterable[Row]) -> defaultdict[str, list[str]]:
    """Service codes of one filing by the vendor row they belong to."""
    out: defaultdict[str, list[str]] = defaultdict(list)
    for row in rows:
        out[row["ROW_ORDER"]].append(row["SERVICE_CODE"])
    return out


def _finances(rows: list[Row]) -> Facts:
    """The auditor, the assets and what the plan spent, from Schedule H."""
    facts: Facts = {}
    for row in rows:
        facts |= {"finances": _facts(row, _FINANCE_AMOUNTS, zeros=False)}
        auditor = _firm(row, "ACCOUNTANT", _AUDITOR_FIELDS)
        if auditor:
            if opinion := _OPINIONS.get(row["ACCTNT_OPINION_TYPE_CD"]):
                auditor["opinion"] = opinion
            facts["auditor"] = auditor
    return facts


def _named_vendors(plan: Facts, contracts: list[Facts], paid: list[Facts]) -> list[Facts]:
    """Each vendor of a plan once for each role it has, with its published pay."""
    out: list[Facts] = []

    def add(role: str, name: JsonValue, *amounts: JsonValue) -> None:
        if name:
            known = [cast("float", amount) for amount in amounts if amount is not None]
            pay = sum(known) if known else None
            out.append({"role": role, "name": name, "paid": pay, "plan": plan["plan_number"]})

    for contract in contracts:
        add("insurer", contract.get("insurer"), _premiums(contract) or None)
        for broker in cast("list[Facts]", contract["brokers"]):
            add("broker", broker.get("name"), broker.get("commissions"), broker.get("fees"))
    for vendor in paid:
        for role in cast("list[str]", vendor["roles"]):
            add(role, vendor.get("name"), vendor.get("direct_pay"), vendor.get("indirect_pay"))
    if auditor := plan.get("auditor"):
        add("auditor", cast("Facts", auditor).get("name"))
    return out


def _summary(vendors: list[Facts]) -> Facts:
    """Every vendor by role across the plans shown, the best paid first."""
    roles: defaultdict[str, dict[str, Facts]] = defaultdict(dict)
    for vendor in vendors:
        label = {"label": _PERSONAL} if _maybe_person(str(vendor["name"])) else {}
        kept = roles[str(vendor["role"])].setdefault(
            _joined(str(vendor["name"])),
            {"name": vendor["name"], "paid": None, "plan_numbers": [], **label},
        )
        if vendor["paid"] is not None:
            kept["paid"] = cast("float", kept["paid"] or 0) + cast("float", vendor["paid"])
        numbers = cast("list[JsonValue]", kept["plan_numbers"])
        if vendor["plan"] not in numbers:
            numbers.append(vendor["plan"])
    return {
        role: [*sorted(held.values(), key=lambda v: -cast("float", v["paid"] or 0))[:10]]
        for role in ("broker", "insurer", *_ROLES)
        if (held := roles.get(role))
    }


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [BenefitProvidersAdapter(settings, http)]
