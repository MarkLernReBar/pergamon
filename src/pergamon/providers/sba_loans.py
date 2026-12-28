"""Small companies that borrowed with SBA backing, from the loan files on data.sba.gov.

The U.S. Small Business Administration (SBA) posts every 7(a) and 504 loan since October 1990 as six
large CSV files, and every Paycheck Protection Program (PPP) loan as thirteen. There is no search
API. The 7(a) and 504 files are in order of approval date. The PPP file of loans of $150,000 and
more is in order of state. So a few small reads find where a period or a state starts, and only that
part of a file is read.

The twelve files of PPP loans under $150,000 hold 4.8 GB and are left out.
"""

from __future__ import annotations

import asyncio
import csv
import heapq
import html
import io
import json
import re
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from difflib import get_close_matches
from functools import lru_cache
from hashlib import sha256
from importlib import resources
from itertools import islice, pairwise
from typing import Any, Literal, cast
from urllib.parse import urljoin

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import STATE_CODES, US_STATES
from pergamon.company_names import SAME_WORD, full_words
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Award, Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory
from pergamon.providers.census_business import _KINDS, _last_words, _listed, _shared
from pergamon.providers.census_business import _words as _industry_words
from pergamon.providers.cms_owners import _COMPANY, _PERSON_NAME, _SKIPPED_WORDS, _fold, _words

HOST = "data.sba.gov"
_LOAN_PAGE = f"https://{HOST}/dataset/7a-504-foia"
_PPP_PAGE = f"https://{HOST}/dataset/ppp-foia"
_AGENCY = "U.S. Small Business Administration"
_BLOCK_BYTES = 8_000_000
# Longer than any row, so a block always ends on a whole row.
_ROW_ROOM = 8_000
_KEPT_BYTES = 100_000_000
_TIMEOUT_SECONDS = 60.0
_MAX_YEARS = 7
_MAX_OFFSET = 20_000
_MAX_NAMES = 10
_TERRITORIES = {
    "puerto rico": "PR",
    "guam": "GU",
    "virgin islands": "VI",
    "us virgin islands": "VI",
    "american samoa": "AS",
    "northern mariana islands": "MP",
}
_CITIES = {
    "NYC": "NEWYORK",
    "NEWYORKCITY": "NEWYORK",
    "LA": "LOSANGELES",
    "SF": "SANFRANCISCO",
    "DC": "WASHINGTON",
    "WASHINGTONDC": "WASHINGTON",
}
# Everyday names of lenders that the files list under another name, by their letters and digits.
_LENDERS = {
    "MT": ("M&T Bank", "Manufacturers and Traders"),
    "53": ("Fifth Third",),
    "BOA": ("Bank of America",),
    "BOFA": ("Bank of America",),
    "BMOHARRIS": ("BMO Bank",),
    "WSFS": ("Wilmington Savings Fund",),
}
# Live Oak Bank is listed as Live Oak Banking Company, and Zions Bank as Zions Bancorporation.
_LENDER_WORDS = {
    "OF": "OF(?: THE)?",
    **dict.fromkeys(("BANK", "BANKING"), "BAN[KC](?:S|ING|ORP|ORPORATION|SHARES)?"),
}
# NAICS codes that a later edition replaced, as old code and new code, older editions first. The
# 2022 codes start with loans of October 2022. PPP loans have 2017 codes.
_CODE_CHANGES = tuple(
    (old, new)
    for line in (
        "211111 211120 221119 221118 314912 314910 322121 322120 322122 322120 323110 323111",
        "323112 323111 323114 323111 323115 323111 323119 323111 332116 332119 332212 332216",
        "333220 333249 333298 333249 333319 333318 333512 333517 333513 333517 333518 333519",
        "333911 333914 334119 334118 336399 336390 339911 339910 339932 339930 441221 441228",
        "441229 441228 443111 443141 443112 443142 443120 443142 443130 443142 452111 452210",
        "452112 452210 452910 452311 452990 452319 454111 454110 454112 454110 454113 454110",
        "454311 454310 454312 454310 454319 454310 517110 517311 517210 517312 532220 532281",
        "532230 532282 532291 532283 532292 532284 541711 541714 541712 541715 722110 722511",
        "722211 722513 722212 722514 722213 722515",
        # From 2017 to 2022.
        "315110 315120 315190 315120 315220 315250 315240 315250 315280 315250 316992 316990",
        "316998 316990 321213 321215 321214 321215 333244 333248 333249 333248 333314 333310",
        "333316 333310 333318 333310 333997 333998 333999 333998 334613 334610 334614 334610",
        "335110 335139 335121 335131 335122 335132 335129 335139 335911 335910 335912 335910",
        "336111 336110 336112 336110 337124 337126 337125 337126 424320 424350 424330 424350",
        "441228 441227 441310 441330 441320 441340 442110 449110 442210 449121 442291 449122",
        "442299 449129 443141 449210 443142 449210 444130 444140 444190 444180 444210 444230",
        "444220 444240 445120 445131 445210 445240 445220 445250 445299 445298 445310 445320",
        "446110 456110 446120 456120 446130 456130 446191 456191 446199 456199 447110 457110",
        "447190 457120 448110 458110 448120 458110 448130 458110 448140 458110 448150 458110",
        "448190 458110 448210 458210 448310 458310 448320 458320 451110 459110 451120 459120",
        "451130 459130 451140 459140 451211 459210 451212 459210 452210 455110 452311 455211",
        "452319 455219 453110 459310 453210 459410 453220 459420 453310 459510 453910 459910",
        "453920 459920 453930 459930 453991 459991 453998 459999 454210 445132 454310 457210",
        "511110 513110 511120 513120 511130 513130 511140 513140 511191 513191 511199 513199",
        "511210 513210 515111 516110 515112 516110 515120 516120 515210 516210 517311 517111",
        "517312 517112 517312 517122 517911 517121 517919 517810 519120 519210 519130 516210",
        "519130 519290 519190 519290 522298 522299 523110 523150 523120 523150 523130 523160",
        "523140 523160 523920 523940 523930 523940 811112 811114 811113 811114 811118 811114",
        "811211 811210 811212 811210 811213 811210 811219 811210",
    )
    for old, new in zip(line.split()[::2], line.split()[1::2], strict=True)
)
_ONLINE_SHOPS = "454110"
_LOAN_LINK = re.compile(
    r'href="([^"]*/FOIA_(7a|504)_FY(\d{4})_(?:FY(\d{4})|Present)_asof_(\d{6})\.csv)"'
)
_PPP_LINK = re.compile(r'href="([^"]*/public_150k_plus_(\d{6})\.csv)"')
# A street address can hold a line break, so a row is known by how it starts.
_LOAN_ROW = re.compile(rb'\n(?="\d{4}-\d\d-\d\d",")')
_PPP_ROW = re.compile(rb"\n(?=\d{10},\d\d/\d\d/\d{4},)")
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")

_LOAN_FIELDS = {
    "BorrName": "borrower_name",
    "BorrStreet": "street",
    "BorrCity": "city",
    "BorrState": "state",
    "BorrZip": "zip",
    "GrossApproval": "loan_amount",
    "SBAGuaranteedApproval": "sba_guaranteed_amount",
    "ApprovalDate": "approval_date",
    "ApprovalFY": "approval_fiscal_year",
    "FirstDisbursementDate": "first_paid_out_date",
    "InitialInterestRate": "initial_interest_rate_percent",
    "FixedorVariableInterestInd": "interest_type",
    "TermInMonths": "term_months",
    "RevolverStatus": "is_revolving",
    "JobsSupported": "jobs_supported",
    "NaicsCode": "naics_code",
    "NaicsDescription": "industry",
    "FranchiseName": "franchise",
    "FranchiseCode": "franchise_code",
    "Lender": "lender",
    "LocationID": "lender_id",
    "LenderStreet": "lender_street",
    "LenderCity": "lender_city",
    "LenderState": "lender_state",
    "LenderZip": "lender_zip",
    "BankFDICNumber": "lender_fdic_number",
    "BankNCUANumber": "lender_ncua_number",
    "ThirdPartyLender_Name": "first_mortgage_bank",
    "ThirdPartyLender_City": "first_mortgage_bank_city",
    "ThirdPartyLender_State": "first_mortgage_bank_state",
    "ThirdPartyDollars": "first_mortgage_amount",
    "PaidInFullDate": "paid_in_full_date",
    "ChargeOffDate": "charge_off_date",
    "GrossChargeOffAmount": "charged_off_amount",
    "BusinessType": "business_type",
    "BusinessAge": "business_age",
    "ProcessingMethod": "loan_type",
    "CollateralInd": "has_collateral",
    "SoldSecMrktInd": "sold_to_investors",
    "ProjectCounty": "project_county",
    "ProjectState": "project_state",
    "CongressionalDistrict": "congressional_district",
    "SBADistrictOffice": "sba_district_office",
}
_PPP_FIELDS = {
    "BorrowerName": "borrower_name",
    "BorrowerAddress": "street",
    "BorrowerCity": "city",
    "BorrowerState": "state",
    "BorrowerZip": "zip",
    "JobsReported": "employees_reported",
    "DateApproved": "loan_date",
    "CurrentApprovalAmount": "loan_amount",
    "InitialApprovalAmount": "loan_amount_at_first",
    "UndisbursedAmount": "amount_not_paid_out",
    "ForgivenessAmount": "forgiven_amount",
    "ForgivenessDate": "forgiven_date",
    "LoanStatus": "status",
    "LoanStatusDate": "status_date",
    "Term": "term_months",
    "SBAGuarantyPercentage": "sba_guaranty_percent",
    "NAICSCode": "naics_code",
    "FranchiseName": "franchise",
    "BusinessType": "business_type",
    "BusinessAgeDescription": "business_age",
    "NonProfit": "is_nonprofit",
    "ServicingLenderName": "lender",
    "ServicingLenderLocationID": "lender_id",
    "ServicingLenderAddress": "lender_street",
    "ServicingLenderCity": "lender_city",
    "ServicingLenderState": "lender_state",
    "ServicingLenderZip": "lender_zip",
    "OriginatingLender": "first_lender",
    "OriginatingLenderLocationID": "first_lender_id",
    "OriginatingLenderCity": "first_lender_city",
    "OriginatingLenderState": "first_lender_state",
    "ProjectCity": "project_city",
    "ProjectCountyName": "project_county",
    "ProjectState": "project_state",
    "ProjectZip": "project_zip",
    "CD": "congressional_district",
    "RuralUrbanIndicator": "rural_or_urban",
    "HubzoneIndicator": "in_hubzone",
    "LMIIndicator": "in_low_income_area",
    "LoanNumber": "loan_number",
    "SBAOfficeCode": "sba_office_code",
}
_PPP_USES = {
    "PAYROLL_PROCEED": "payroll",
    "RENT_PROCEED": "rent",
    "UTILITIES_PROCEED": "utilities",
    "MORTGAGE_INTEREST_PROCEED": "mortgage_interest",
    "HEALTH_CARE_PROCEED": "health_care",
    "DEBT_INTEREST_PROCEED": "debt_interest",
    "REFINANCE_EIDL_PROCEED": "refinance_eidl",
}
_PPP_OWNER = {
    "Race": "race",
    "Ethnicity": "ethnicity",
    "Gender": "gender",
    "Veteran": "veteran",
}
_LENDER_7A = {
    "Lender": "BankName",
    "LenderStreet": "BankStreet",
    "LenderCity": "BankCity",
    "LenderState": "BankState",
    "LenderZip": "BankZip",
}
_LENDER_504 = {
    "Lender": "CDC_Name",
    "LenderStreet": "CDC_Street",
    "LenderCity": "CDC_City",
    "LenderState": "CDC_State",
    "LenderZip": "CDC_Zip",
}
_ONLY_7A = frozenset(
    "SBAGuaranteedApproval InitialInterestRate FixedorVariableInterestInd RevolverStatus "
    "BankFDICNumber BankNCUANumber SoldSecMrktInd".split()
)
_ONLY_504 = frozenset(column for column in _LOAN_FIELDS if column.startswith("ThirdParty"))
_SHARED = {"AsOfDate", "Program", "LoanStatus", *_LOAN_FIELDS} - set(_LENDER_7A)
_NEEDED = {
    "7(a)": (_SHARED - _ONLY_504) | set(_LENDER_7A.values()),
    "504": (_SHARED - _ONLY_7A) | set(_LENDER_504.values()),
    "PPP": {*_PPP_FIELDS, *_PPP_USES, *_PPP_OWNER, "ProcessingMethod"},
}
_NUMBERS = frozenset(
    "loan_amount sba_guaranteed_amount approval_fiscal_year initial_interest_rate_percent "
    "term_months jobs_supported first_mortgage_amount charged_off_amount employees_reported "
    "loan_amount_at_first amount_not_paid_out forgiven_amount sba_guaranty_percent".split()
)
_FLAGS = frozenset(
    "is_revolving has_collateral sold_to_investors is_nonprofit in_hubzone "
    "in_low_income_area".split()
)
_CODES = {"F": "fixed", "V": "variable", "R": "rural", "U": "urban"}
_STATUSES = {
    "EXEMPT": "open",
    "COMMIT": "not_paid_out",
    "NOT FUNDED": "not_paid_out",
    "PIF": "paid_in_full",
    "P I F": "paid_in_full",
    "CHGOFF": "charged_off",
    "CANCLD": "cancelled",
    "CLOSED": "closed",
}
_AGES = {
    "startup": ("Startup",),
    "new": ("New",),
    "existing": ("Existing", "Less than"),
    "change_of_ownership": ("Change",),
}
_GROUPS = {
    "lender": ("Lender", "LenderCity", "LenderState"),
    "first_mortgage_bank": (
        "ThirdPartyLender_Name",
        "ThirdPartyLender_City",
        "ThirdPartyLender_State",
    ),
    "franchise": ("FranchiseName",),
    "industry": ("NaicsCode", "NaicsDescription"),
    "state": ("BorrState",),
    "county": ("ProjectCounty", "ProjectState"),
    "city": ("BorrCity", "BorrState"),
    "zip": ("BorrZip",),
}
_GROUP_KEYS = {
    "lender": ("lender", "city", "state"),
    "first_mortgage_bank": ("first_mortgage_bank", "city", "state"),
    "franchise": ("franchise",),
    "industry": ("naics_code", "industry"),
    "state": ("state",),
    "county": ("county", "state"),
    "city": ("city", "state"),
    "zip": ("zip",),
}
_SOLE_OWNERS = re.compile(r"INDIVIDUAL|Sole Prop|Self-Employed|Independent Contractor", re.I)
_PERSONAL = "This may be one person. The name and address may be personal."
_OWNER_LABEL = "The owners' own answers about themselves. This is personal."
_LOAN_NOTE = (
    "The SBA updates these files about a month after each quarter ends. They have no phone, "
    "email, website or contact person. jobs_supported is the lender's own estimate of jobs "
    "created and kept. Nobody checks it, it is not a headcount, and 0 can mean not given. Status "
    "open means paid out and not yet repaid. The SBA does not say whether payments are late. A "
    "lender is the one that holds the loan now. On a 504 loan the lender is a nonprofit "
    "development company, loan_amount is only its part, and a bank lends first_mortgage_amount "
    "beside it."
)
_PPP_NOTE = (
    "Only PPP loans of $150,000 and more are read. The loans under $150,000 fill twelve files of "
    "4.8 GB, too large for a live search, so most companies with few employees are not here. "
    "employees_reported is what the company put on its application in 2020 or 2021, at most 500. "
    "It is not a headcount for today. A company can have two loans, a first and a second. The "
    "file gives no industry name, only the code. In use_of_loan an amount of 1 means a ticked box. "
    "A few loans have no state in the file and cannot be found here."
)

Program = Literal["7a", "504"]
Status = Literal["open", "not_paid_out", "paid_in_full", "charged_off", "cancelled", "closed"]
Age = Literal["startup", "new", "existing", "change_of_ownership"]
Group = Literal[
    "lender", "first_mortgage_bank", "franchise", "industry", "state", "county", "city", "zip"
]
Row = Sequence[str]
Columns = dict[str, int]


class _Filters(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None,
        min_length=2,
        max_length=30,
        description="State of the company's address, such as Texas or TX.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City of the company's address, such as Austin or Austin, TX.",
    )
    zip: str | None = Field(
        default=None,
        pattern=r"^\d{3,5}(-\d{4})?$",
        description="ZIP code of the company's address, or its first 3 or 4 digits.",
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="County of the project, such as Travis. Add the state.",
    )
    naics: str | None = Field(
        default=None,
        pattern=r"^\d{2,6}$",
        description=(
            "NAICS industry code or its first digits, such as 722511 or 238. Codes change every "
            "five years and older loans can keep an older code."
        ),
    )
    industry: str | None = Field(
        default=None,
        min_length=3,
        max_length=80,
        description="Kind of business in plain words, such as restaurants, dentists or trucking.",
    )
    franchise: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description="Franchise brand that the lender marked on the loan, such as The UPS Store.",
    )
    lender: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Bank or other lender, such as Chase, Newtek or US Bank.",
    )
    min_amount: float | None = Field(default=None, ge=0, description="Smallest loan in dollars.")
    max_amount: float | None = Field(default=None, ge=0, description="Largest loan in dollars.")

    @model_validator(mode="before")
    @classmethod
    def _place_with_state(cls, data: Any) -> Any:
        """Read Austin, TX as a city and a state."""
        for key in ("city", "county"):
            if isinstance(data, dict) and isinstance(data.get(key), str):
                place, comma, state = data[key].rpartition(",")
                if comma and _state(state):
                    if data.get("state") and _state(str(data["state"])) != _state(state):
                        raise ValueError(f"{key} and state name two different states")
                    data = {**data, key: place, "state": state}
        return data

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        code = _state(value) if value else None
        if value and not code:
            raise ValueError("Use a US state or territory such as Texas, TX or PR")
        return code

    @model_validator(mode="after")
    def _amounts_in_order(self) -> _Filters:
        if self.min_amount and self.max_amount and self.min_amount > self.max_amount:
            raise ValueError("min_amount is larger than max_amount")
        return self


class _LoanFilters(_Filters):
    program: Program | None = Field(
        default=None,
        description=(
            "7a for general business loans, 504 for buildings and large equipment. Leave out for "
            "both."
        ),
    )
    approved_from: date | None = Field(
        default=None,
        description=(
            "First approval date, such as 2026-01-01. Leave out for the newest 12 months, or for "
            "7 years when you name a company. The files start in October 1990."
        ),
    )
    approved_to: date | None = Field(
        default=None,
        description="Last approval date. One call covers at most 7 years.",
    )
    status: Status | None = Field(
        default=None,
        description=(
            "open means paid out and not repaid yet, not_paid_out means approved only, charged_off "
            "means the lender gave up on it. Leave out for every loan that was not cancelled."
        ),
    )
    business_age: Age | None = Field(
        default=None,
        description=(
            "startup means the loan opens the business, new means up to 2 years old, "
            "change_of_ownership means the loan buys an existing business."
        ),
    )
    min_jobs: int | None = Field(
        default=None, ge=0, description="Fewest jobs supported, as the lender estimated them."
    )
    max_jobs: int | None = Field(
        default=None, ge=0, description="Most jobs supported, as the lender estimated them."
    )

    @model_validator(mode="after")
    def _in_order(self) -> _LoanFilters:
        if self.approved_from and self.approved_to and self.approved_from > self.approved_to:
            raise ValueError("approved_from is after approved_to")
        if self.min_jobs and self.max_jobs is not None and self.min_jobs > self.max_jobs:
            raise ValueError("min_jobs is larger than max_jobs")
        return self


_LIMIT = Field(default=10, ge=1, le=100, description="How many rows to return.")
_OFFSET = Field(default=0, ge=0, le=_MAX_OFFSET, description="How many matching rows to skip.")
_COMPANY_FIELD = Field(
    default=None,
    min_length=2,
    max_length=120,
    description=(
        "Name of the company that borrowed, in any spelling. A small business can be listed under "
        "its owner's name."
    ),
)


class LoanSearch(_LoanFilters):
    company: str | None = _COMPANY_FIELD
    sort: Literal["newest", "largest", "most_jobs"] = Field(
        default="newest", description="Which loans come first."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET


class LoanRank(_LoanFilters):
    group_by: Group = Field(
        default="lender",
        description=(
            "What to rank. first_mortgage_bank is the bank beside a 504 loan. franchise ranks "
            "brands."
        ),
    )
    sort: Literal["loans", "amount", "jobs"] = Field(
        default="loans", description="Rank by number of loans, total dollars or jobs supported."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def _bank_beside_504(self) -> LoanRank:
        if self.group_by == "first_mortgage_bank":
            if self.program == "7a":
                raise ValueError("Only 504 loans have a first_mortgage_bank")
            self.program = "504"
        return self


class PppSearch(_Filters):
    state: str = Field(
        min_length=2,
        max_length=30,
        description="State of the company's address, as a name or two letters. Always needed.",
    )
    company: str | None = _COMPANY_FIELD
    min_employees: int | None = Field(
        default=None, ge=0, le=500, description="Fewest employees on the application."
    )
    max_employees: int | None = Field(
        default=None, ge=0, le=500, description="Most employees on the application."
    )
    sort: Literal["most_employees", "largest", "newest"] = Field(
        default="most_employees", description="Which loans come first."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def _in_order(self) -> PppSearch:
        low, high = self.min_employees, self.max_employees
        if low and high is not None and low > high:
            raise ValueError("min_employees is larger than max_employees")
        return self


def _state(value: str) -> str | None:
    plain = " ".join(re.findall(r"[a-z]+", value.casefold().replace(".", "")))
    code = US_STATES.get(plain) or _TERRITORIES.get(plain) or plain.upper()
    return code if code in STATE_CODES or code in _TERRITORIES.values() else None


def _plain(text: str) -> str:
    """Read web codes. &#39; and &amp; are common, and some PPP names hold %27 and %26."""
    return html.unescape(re.sub(r"%(26|27|3B)", lambda found: chr(int(found[1], 16)), text))


def _spelling(text: str, skipped: frozenset[str] = _SKIPPED_WORDS, *, whole: bool = False) -> str:
    """A name as plain words with a space on both ends, without The, Inc and the like.

    ``whole`` writes short forms out, so that BROS and BROTHERS are one word.
    """
    words = _words(_plain(text))
    if whole:
        words = full_words(words)
    return f" {' '.join([w for w in words if w not in skipped] or words)} "


def _lender_spelling(text: str) -> str:
    """Keep Of, so that Bank of America is not Woori America Bank. FCU means credit union."""
    # S & T Bank is not T Bank.
    text = re.sub(r"\b(\w) ?& ?(\w)\b", r"\1\2", _plain(text))
    name = _spelling(text, _SKIPPED_WORDS - {"OF", "THE"})
    # Bank of the West is not Citizens Bank of West Virginia.
    name = re.sub(r"(?<! OF) THE | (?:NATIONAL ASSOCIATION|NA) $", " ", name)
    return re.sub(r" (?:(?:FEDERAL )?(?:CREDIT UNION|CU)|FCU) ", " CU ", name)


_known_spelling = lru_cache(maxsize=50_000)(_spelling)
_known_lender = lru_cache(maxsize=50_000)(_lender_spelling)


@lru_cache(maxsize=50_000)
def _place(text: str) -> str:
    joined = "".join(_words(_plain(text)))
    return _CITIES.get(joined, joined)


@lru_cache(maxsize=10_000)
def _county(text: str) -> str:
    return "".join(word for word in _words(_plain(text)) if word not in ("COUNTY", "PARISH"))


def _loose(word: str) -> str:
    """A pattern for one word that allows a gap at any letter and a singular or plural end."""
    end = " ?S?"
    if len(word) > 4 and word.endswith(("Y", "IES")):
        word, end = re.sub(r"(?:Y|IES)$", "", word), " ?(?:Y|IE) ?S?"
    elif len(word) > 3 and word.endswith("S") and not word.endswith("SS"):
        word = word[:-1]
    return " ?".join(word) + end


def _typed_words(typed: str, label: str) -> list[str]:
    spelled = _lender_spelling(typed) if label == "lender" else _spelling(typed)
    if words := [word for word in spelled.split() if word != "NA"]:
        return words
    raise InvalidOptions(f"{label} needs at least one letter or number")


@lru_cache(maxsize=10_000)
def _industry_spelling(name: str) -> str:
    """Grocery (except Convenience) Stores are not convenience stores."""
    return _spelling(re.sub(r"\(except[^)]*\)?", " ", name))


def _named(typed: str, label: str) -> Callable[[str], bool]:
    """Match a name with the typed words side by side, or with all of them in any order.

    The words of a lender have to keep their order, since many banks share the same few words.
    """
    lender = label == "lender"
    # A short word means little on its own, so J & J, US Bank and El Patron stay together.
    groups: list[list[str]] = [[]]
    for word in _typed_words(typed, label):
        groups[-1].append((lender and _LENDER_WORDS.get(word)) or _loose(word))
        if len(word) > 2:
            groups.append([])
    if len(groups) > 1:
        rest = groups.pop()
        groups[-1] += rest
    parts = [" ?".join(group) for group in groups]
    patterns = [f"^ {' (?:.* )?'.join(parts)} "] if lender else [f" {part} " for part in parts]
    whole, apart = re.compile(f" {' ?'.join(parts)} "), [re.compile(p) for p in patterns]

    def fits(name: str) -> bool:
        return bool(whole.search(name)) or all(pattern.search(name) for pattern in apart)

    return fits


def _lender_named(typed: str) -> Callable[[str], bool]:
    core = "".join(word for word in _typed_words(typed, "lender") if word != "BANK")
    tests = [_named(name, "lender") for name in _LENDERS.get(core, (typed,))]
    return lambda name: any(fits(name) for fits in tests)


def _other_codes(codes: Sequence[str]) -> set[str]:
    """The codes that the same businesses have in other editions of NAICS."""
    newer, older = set(codes), set(codes)
    for old, new in _CODE_CHANGES:
        if old.startswith(tuple(newer)):
            newer.add(new)
    for old, new in reversed(_CODE_CHANGES):
        if new.startswith(tuple(older)):
            older.add(old)
    return {code for code in newer | older if not code.startswith(tuple(codes))}


@lru_cache(maxsize=1)
def _industry_names() -> dict[str, str]:
    path = resources.files("pergamon.data").joinpath("census_business_words.json")
    groups = json.loads(path.read_text(encoding="utf-8"))
    return {
        code: _industry_spelling(name) for group in groups for code, name in group["codes"].items()
    }


@lru_cache(maxsize=100)
def _industry_codes(typed: str) -> tuple[tuple[str, ...], bool]:
    """First digits of the codes that everyday words mean, and whether the words are well known."""
    typed = re.sub(r"(?i)\bretail(?:ers?)?\b", "stores", typed)
    words = _industry_words(typed)
    entry = _listed(set(words)) or _shared(set(words))
    # The Census word list knows farms but has no code for them.
    codes = (list(entry[0]) or ["111", "112"]) if entry else []
    # Clothing stores are also women's clothing stores, by name.
    if not entry or "shop" in words:
        fits = _named(typed, "industry")
        codes += [c for c, name in _industry_names().items() if fits(name) and c not in codes]
    if not codes and (end := _last_words(words)):
        codes = list(end[0])
    # A clothing store does not make clothes or sell them to other shops.
    if "shop" in words:
        shops = [c for c in codes if c.startswith(_KINDS["shop"]) or c[0] != "3" and c[:2] != "42"]
        codes = shops or codes
    ends = [code.split("-") for code in codes]
    codes = [str(n) for end in ends for n in range(int(end[0]), int(end[-1]) + 1)]
    return (*codes, *sorted(_other_codes(codes))) if codes else (), entry is not None


def _could_fit(typed: str) -> Callable[[str], bool]:
    """A quick look at a raw name for the longest typed word. It only rules names out."""
    words = [w for w in _spelling(typed).split() if w not in ("ST", "MT", "FT", *SAME_WORD)] or [""]
    stem = re.sub(r"(?:Y|IES|S)$", "", max(words, key=len))
    quick = re.compile(r"[\W_]*".join(stem), re.IGNORECASE)
    return lambda name: not name.isascii() or ";" in name or "%" in name or bool(quick.search(name))


def _number(text: str) -> float | int | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def _iso(text: str) -> str | None:
    month, _, rest = text.partition("/")
    day, _, year = rest.partition("/")
    return f"{year}-{month}-{day}" if year else text or None


def _value(key: str, text: str) -> JsonValue:
    # Some names hold web codes such as &amp;. One PPP type has a broken byte in place of a dash.
    text = " ".join(_plain(text).replace("\ufffd", "-").split())
    if key in _NUMBERS:
        return _number(text)
    if key in _FLAGS:
        return {"Y": True, "N": False}.get(text)
    if key in ("interest_type", "rural_or_urban"):
        return _CODES.get(text)
    if key.endswith("_date"):
        return _iso(text)
    return text or None


def _personal_label(name: str, business_type: str) -> str | None:
    plain = " ".join(_fold(_plain(name)).split())
    if _COMPANY.search(plain):
        return None
    if _SOLE_OWNERS.search(business_type) or _PERSON_NAME.fullmatch(plain):
        return _PERSONAL
    return None


def _inside(typed: str, names: set[str]) -> list[str]:
    """Published names whose words are all in the typed text, longest first."""
    words = {*_spelling(typed).split()}
    parts = {part.strip() for name in names for part in re.split(r"[/;,]", _plain(name))}
    held = {part: _spelling(part).split() for part in parts}
    return sorted(
        (part for part, own in held.items() if {*own} <= words and len("".join(own)) > 5),
        key=lambda part: (-len(part), part),
    )


def _close(typed: str, names: set[str]) -> str:
    """Published names that look like the typed one."""
    words = _spelling(typed).split()
    starts = {
        " ".join(_spelling(name).split()[: len(words)]): " ".join(_plain(name).split())
        for name in sorted(names)
    }
    near = get_close_matches(" ".join(words), starts, n=5, cutoff=0.75)
    close = dict.fromkeys([*_inside(typed, names), *(starts[key] for key in near)])
    return f"Names that look close: {', '.join(islice(close, 5))}." if close else ""


def _years_before(day: date, years: int) -> date:
    """The first day of a period of whole years that ends on this day."""
    after = day + timedelta(days=1)
    return after.replace(year=after.year - years, day=min(after.day, 28))


@dataclass(frozen=True, slots=True)
class _File:
    """One published file and the approval dates it covers."""

    program: str
    url: str
    first: str
    last: str
    as_of: str


@dataclass(slots=True)
class _Part:
    """The rows of one file that a question needs, still packed."""

    file: _File
    at: Columns
    blocks: list[bytes]

    def rows(self, key: str) -> Iterator[Row]:
        """Every row in order. A row out of order would mean that others were missed."""
        column, width, last = self.at[key], max(self.at.values()), ""
        for block in self.blocks:
            content = io.BytesIO(zlib.decompress(block))
            for row in csv.reader(
                io.TextIOWrapper(content, encoding="utf-8", errors="replace", newline="")
            ):
                if len(row) <= width or row[column] < last:
                    raise UpstreamError(f"The SBA changed the layout or order of {self.file.url}")
                last = row[column]
                yield row


@dataclass(slots=True)
class _Tally:
    """What one read found, and how many rows passed each filter in turn."""

    read: int = 0
    passed: Counter[str] = field(default_factory=Counter)
    seen: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    matched: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    found: int = 0
    amount: float = 0
    people: float = 0


@dataclass(frozen=True, slots=True)
class _Test:
    label: str
    wanted: str
    fits: Callable[[Row], bool]
    # Columns whose published names are worth showing when a name was typed.
    names: tuple[int, ...] = ()


class _SortedFile:
    """Read the rows between two keys from a large CSV file that is sorted by one column."""

    def __init__(
        self, adapter: SbaLoansAdapter, file: _File, key: str, starts: re.Pattern[bytes]
    ) -> None:
        self._adapter, self.file, self._key, self._starts = adapter, file, key, starts
        self._size = min(_BLOCK_BYTES, adapter.settings.max_response_bytes // 2)
        self._version: str | None = None
        self._total = 0
        self._columns: Columns = {}

    async def _bytes(self, start: int, size: int) -> bytes:
        reply = await self._adapter.get(
            self.file.url,
            # A packed reply would make byte offsets meaningless.
            {"Range": f"bytes={start}-{start + size - 1}", "Accept-Encoding": "identity"},
        )
        found = _CONTENT_RANGE.fullmatch(reply.header("content-range") or "")
        if reply.status_code != 206 or found is None or int(found[1]) != start:
            raise UpstreamError("The SBA stopped serving parts of its loan files")
        version = f"{reply.header('etag') or reply.header('last-modified')} {found[3]}"
        if self._version not in (None, version):
            self._adapter.memory = Memory()
            raise UpstreamError("The SBA replaced a loan file during the read. Try again.")
        self._version, self._total = version, int(found[3])
        return reply.content

    async def open(self) -> _SortedFile:
        head = (await self._bytes(0, _ROW_ROOM)).split(b"\n", 1)[0].decode("utf-8-sig")
        names = next(csv.reader([head.strip()]))
        self._columns = {name: index for index, name in enumerate(names)}
        if missing := sorted(_NEEDED[self.file.program] - self._columns.keys()):
            raise UpstreamError(f"{self.file.url} no longer has these columns: {missing}")
        lender = {"7(a)": _LENDER_7A, "504": _LENDER_504}.get(self.file.program, {})
        self._columns |= {ours: self._columns[theirs] for ours, theirs in lender.items()}
        return self

    def _start(self, block: int) -> int:
        # One byte early, so that a row that starts right on the edge is seen.
        return max(0, block * self._size - 1)

    async def _first_key(self, block: int) -> str | None:
        async def build() -> str | None:
            content = await self._bytes(self._start(block), _ROW_ROOM * 2)
            found = self._starts.search(content)
            if not found:
                return None
            text = content[found.end() :].decode("utf-8", "replace")
            return next(csv.reader(io.StringIO(text, newline="")))[self._columns[self._key]]

        name = f"key {self.file.url} {self._version} {self._size} {block}"
        return await self._adapter.memory.remember(name, build)

    async def _last_block(self, fits: Callable[[str], bool]) -> int:
        """The last block whose first key fits. The keys before a fitting key fit too."""
        low, high = 0, (self._total - 1) // self._size
        while low < high:
            middle = (low + high + 1) // 2
            key = await self._first_key(middle)
            low, high = (middle, high) if key is not None and fits(key) else (low, middle - 1)
        return low

    async def _block(self, block: int) -> bytes:
        async def build() -> bytes:
            start = self._start(block)
            content = await self._bytes(start, (block + 1) * self._size - start + _ROW_ROOM)
            first = self._starts.search(content)
            after = self._starts.search(content, (block + 1) * self._size - 1 - start)
            whole = after is not None or start + len(content) >= self._total
            if not whole or (first is None and block == 0):
                raise UpstreamError(f"The SBA changed the layout of {self.file.url}")
            rows = content[first.end() : after.end() if after else None] if first else b""
            packed = await asyncio.to_thread(zlib.compress, rows, 1)
            self._adapter.kept_bytes += len(packed)
            return packed

        name = f"rows {self.file.url} {self._version} {self._size} {block}"
        # Few at a time, so that unpacked parts do not pile up in memory.
        async with self._adapter.few:
            return await self._adapter.blocks.remember(name, build)

    async def part(self, low: str, high: str) -> _Part:
        """Every row from the low key to the high key, and some rows around them."""
        first = await self._last_block(lambda key: key < low)
        last = await self._last_block(lambda key: key <= high)
        blocks = await asyncio.gather(*(self._block(n) for n in range(first, last + 1)))
        return _Part(self.file, self._columns, list(blocks))


def _tests(options: _Filters, at: Columns, program: str) -> list[_Test]:
    """The asked filters, quick ones first. The status comes last so its count is of real fits."""
    tests: list[_Test] = []
    ppp = program == "PPP"

    def add(
        label: str, wanted: object, fits: Callable[[Row], bool], names: tuple[int, ...] = ()
    ) -> None:
        tests.append(_Test(label, str(wanted), fits, names))

    def column(loan: str, other: str) -> int:
        return at[other if ppp else loan]

    def between(label: str, index: int, low: float | None, high: float | None) -> None:
        bottom, top = low or 0, float("inf") if high is None else high
        if low is not None or high is not None:
            wanted = f"{bottom:,g} or more" if high is None else f"{bottom:,g} to {top:,g}"

            def fits(row: Row) -> bool:
                value = _number(row[index])
                return value is not None and bottom <= value <= top

            add(label, wanted, fits)

    def named(label: str, typed: str, *indexes: int) -> None:
        lender = label == "lender"
        fits = _lender_named(typed) if lender else _named(typed, label)
        spelling = _lender_spelling if lender else _spelling
        # The same few lenders and brands come back on many rows.
        matches = lru_cache(maxsize=50_000)(lambda name: fits(spelling(name)))
        add(label, typed, lambda r: any(matches(r[i]) for i in indexes), indexes)

    if options.state:
        state = column("BorrState", "BorrowerState")
        add("state", options.state, lambda r: r[state] == options.state)
    if options.zip:
        zip_at, digits = column("BorrZip", "BorrowerZip"), options.zip[:5]
        add("zip", digits, lambda r: r[zip_at].startswith(digits))
    if options.city:
        city_at, city = column("BorrCity", "BorrowerCity"), _place(options.city)
        add("city", options.city, lambda r: _place(r[city_at]) == city, (city_at,))
    if options.county:
        county_at, county = column("ProjectCounty", "ProjectCountyName"), _county(options.county)
        add("county", options.county, lambda r: _county(r[county_at]) == county, (county_at,))
    amount_at = column("GrossApproval", "CurrentApprovalAmount")
    between("amount", amount_at, options.min_amount, options.max_amount)
    if isinstance(options, PppSearch):
        between("employees", at["JobsReported"], options.min_employees, options.max_employees)
    if isinstance(options, _LoanFilters):
        between("jobs", at["JobsSupported"], options.min_jobs, options.max_jobs)
        if options.business_age:
            age_at, ages = at["BusinessAge"], _AGES[options.business_age]
            add("business_age", options.business_age, lambda r: r[age_at].startswith(ages))
    naics_at = column("NaicsCode", "NAICSCode")
    if options.naics:
        code = options.naics
        add("naics", code, lambda r: r[naics_at].startswith(code))
    if options.industry:
        _add_industry(options.industry, naics_at, None if ppp else at["NaicsDescription"], add)
    if options.franchise:
        named("franchise", options.franchise, at["FranchiseName"])
    if options.lender:
        columns = {
            "7(a)": ("Lender",),
            "504": ("Lender", "ThirdPartyLender_Name"),
            "PPP": ("ServicingLenderName", "OriginatingLender"),
        }
        named("lender", options.lender, *(at[name] for name in columns[program]))
    if company := cast("str | None", getattr(options, "company", None)):
        name_at, matches = column("BorrName", "BorrowerName"), _named(company, "company")
        maybe = _could_fit(company)
        full = _named(_spelling(company, whole=True), "company")

        def fits(row: Row) -> bool:
            name = row[name_at]
            return maybe(name) and (matches(_spelling(name)) or full(_spelling(name, whole=True)))

        add("company", company, fits)
    if isinstance(options, _LoanFilters):
        status_at, wanted = at["LoanStatus"], options.status

        def right_status(row: Row) -> bool:
            status = _STATUSES.get(row[status_at])
            return status == wanted if wanted else status != "cancelled"

        add("status", wanted or "not cancelled", right_status)
    return tests


def _add_industry(typed: str, code_at: int, name_at: int | None, add: Callable[..., None]) -> None:
    """Use the industry codes that everyday words mean, or else the published names."""
    codes, known = _industry_codes(typed)
    if name_at is None:
        if not codes:
            raise InvalidOptions(
                f"PPP loans have no industry names and {typed} is not a known kind of business. "
                "Set naics to a code instead"
            )
        add("industry", typed, lambda r: r[code_at].startswith(codes), (code_at,))
        return
    matches = lru_cache(maxsize=5_000)(_named(typed, "industry"))
    add(
        "industry",
        typed,
        lambda r: (
            (bool(codes) and r[code_at].startswith(codes))
            or (not known and matches(_industry_spelling(r[name_at])))
        ),
        (name_at,),
    )


def _matching(
    parts: list[_Part], options: _Filters, tally: _Tally, low: str, high: str
) -> Iterator[tuple[_Part, Row]]:
    """Rows between two keys that pass every filter, in file order."""
    for part in parts:
        ppp = part.file.program == "PPP"
        key = "BorrowerState" if ppp else "ApprovalDate"
        key_at = part.at[key]
        amount_at = part.at["CurrentApprovalAmount" if ppp else "GrossApproval"]
        people_at = part.at["JobsReported" if ppp else "JobsSupported"]
        tests = _tests(options, part.at, part.file.program)
        for row in part.rows(key):
            if not low <= row[key_at] <= high:
                continue
            tally.read += 1
            for test in tests:
                tally.seen[test.label].update([row[i] for i in test.names])
                if not test.fits(row):
                    break
                tally.passed[test.label] += 1
            else:
                tally.found += 1
                tally.amount += _number(row[amount_at]) or 0
                tally.people += _number(row[people_at]) or 0
                for test in tests:
                    if test.names and test.label not in ("city", "county"):
                        for name in {row[i] for i in test.names if row[i]}:
                            # A 504 loan names two lenders, and one may not be the one asked for.
                            if len(test.names) == 1 or test.fits([name] * len(row)):
                                tally.matched[test.label][str(_value("", name))] += 1
                yield part, row


def _check_labels(parts: list[_Part], options: _LoanFilters, low: str, high: str) -> None:
    """Raise when no loan of the period has a label that the status or age filter knows."""
    asked = []
    if options.status:
        asked.append(("LoanStatus", tuple(_STATUSES)))
    if options.business_age:
        asked.append(("BusinessAge", tuple(start for ages in _AGES.values() for start in ages)))
    for column, known in asked:
        labels = {
            row[part.at[column]]
            for part in parts
            for row in part.rows("ApprovalDate")
            if low <= row[part.at["ApprovalDate"]] <= high
        } - {"", "Unanswered"}
        if labels and not any(label.startswith(known) for label in labels):
            raise UpstreamError(
                f"The SBA changed the labels in the column {column}, for example to "
                f"{min(labels)!r}, so this is not evidence that no loan fits"
            )


def _why(options: _Filters, tally: _Tally, tests: list[_Test]) -> list[str]:
    """Say what an empty or short answer left out."""
    notes: list[str] = []
    if not tally.found:
        notes.append(f"No loan fits. {tally.read:,} loans were read.")
    before = tally.read
    for test in tests:
        after = tally.passed[test.label]
        if test.wanted == "not cancelled" and before > after:
            notes.append(
                f"{before - after:,} more fit but were cancelled. Set status to cancelled to "
                "see them."
            )
        elif not tally.found and before:
            notes.append(f"Of those, {after:,} fit {test.label} {test.wanted}.")
            if not after and test.names:
                notes.append(_close(test.wanted, tally.seen[test.label]))
            if not after and test.label == "franchise":
                notes.append(
                    "A lender marks the brand on a loan and some do not. Try the brand as company."
                )
            if not after and test.label == "industry":
                notes.append("Try naics with an industry code.")
            if not after and test.label == "company":
                notes.append("Try fewer words of the name. The file can hold another legal name.")
        before = after
    if options.franchise and tally.matched["franchise"]:
        fits = _named(options.franchise, "franchise")
        shorter = _inside(options.franchise, tally.seen["franchise"])
        if left := [name for name in shorter if not fits(_spelling(name))]:
            notes.append(f"Loans marked {' or '.join(left[:3])} are not counted.")
    if options.naics and len(options.naics) > 2 and (others := _other_codes([options.naics])):
        notes.append(
            "Industry codes change every five years. Older or newer loans can have "
            f"{', '.join(sorted(others))} in place of {options.naics}."
        )
    if options.industry and isinstance(options, _LoanFilters):
        if _ONLINE_SHOPS in _industry_codes(options.industry)[0]:
            notes.append(
                "Since October 2022 an online shop has the code of what it sells, so newer ones "
                "are not found this way."
            )
    for label, names in tally.matched.items():
        if len(names) > _MAX_NAMES:
            notes.append(f"{len(names) - _MAX_NAMES:,} more {label} names matched.")
    return [note for note in notes if note]


def _loan(part: _Part, row: Row) -> dict[str, JsonValue]:
    at = part.at
    facts: dict[str, JsonValue] = {"program": part.file.program}
    facts |= {key: _value(key, row[at[c]]) for c, key in _LOAN_FIELDS.items() if c in at}
    status = row[at["LoanStatus"]].strip()
    facts["status"] = _STATUSES.get(status, status or None)
    facts["status_code"] = status or None
    facts["as_of"] = row[at["AsOfDate"]]
    if label := _personal_label(row[at["BorrName"]], row[at["BusinessType"]]):
        facts["borrower_label"] = label
    return facts


def _ppp_loan(part: _Part, row: Row) -> dict[str, JsonValue]:
    at = part.at
    facts: dict[str, JsonValue] = {"program": "PPP"}
    facts |= {key: _value(key, row[at[c]]) for c, key in _PPP_FIELDS.items()}
    draw = row[at["ProcessingMethod"]]
    facts["draw"] = {"PPP": "first", "PPS": "second"}.get(draw, draw)
    facts["loan_date"] = _iso(row[at["DateApproved"]])
    if facts["status"] == "Exemption 4":
        facts["status"] = "Not repaid or charged off"
    uses = {key: _number(row[at[c]]) for c, key in _PPP_USES.items()}
    facts["use_of_loan"] = {key: value for key, value in uses.items() if value is not None}
    answers = {key: row[at[c]] for c, key in _PPP_OWNER.items()}
    given: dict[str, JsonValue] = {
        k: v for k, v in answers.items() if v and v not in ("Unanswered", "Unknown/NotStated")
    }
    if given:
        facts["owner_answers"] = {**given, "label": _OWNER_LABEL}
    facts["as_of"] = part.file.as_of
    if label := _personal_label(row[at["BorrowerName"]], row[at["BusinessType"]]):
        facts["borrower_label"] = label
    return facts


@dataclass(slots=True)
class _GroupTotal:
    shown: dict[str, JsonValue] = field(default_factory=dict)
    fdic: str | None = None
    programs: Counter[str] = field(default_factory=Counter)
    loans: int = 0
    amount: float = 0
    sba_amount: float = 0
    jobs: float = 0
    charged_off: int = 0
    newest: str = ""


class SbaLoansAdapter(SourceAdapter):
    provider_id = "sba-loans"
    discovery_hosts = (HOST,)

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self._http = http
        self.memory = Memory()
        self.blocks = Memory()
        self.kept_bytes = 0
        self.few = asyncio.Semaphore(4)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SBA small business loans",
            description=(
                "Every SBA 7(a) and 504 loan since October 1990 with the company, lender, amount, "
                "terms, industry, franchise brand and jobs supported, updated each quarter. Also "
                "PPP loans of $150,000 and more with the number of employees in 2020 or 2021."
            ),
            homepage=_LOAN_PAGE,
            license="U.S. Government Works, https://www.usa.gov/publicdomain/label/1.0/",
            attribution=f"{_AGENCY}, 7(a) and 504 FOIA and PPP FOIA datasets on {HOST}",
            capabilities=(
                CapabilityDescriptor(
                    id="loans.search",
                    summary=(
                        "Which small companies just got an SBA loan in a state, city, ZIP, "
                        "industry or franchise brand, how much, when and from which bank? Also "
                        "shows whether one company borrowed."
                    ),
                    input_model=LoanSearch,
                ),
                CapabilityDescriptor(
                    id="loans.rank",
                    summary=(
                        "Which banks make the most SBA loans, and which franchise brands, "
                        "industries, cities or states get the most, by number of loans, amount "
                        "or jobs?"
                    ),
                    input_model=LoanRank,
                ),
                CapabilityDescriptor(
                    id="ppp_loans.search",
                    summary=(
                        "How many employees did a company report on its PPP loan in 2020 or 2021? "
                        "Finds companies in one state by name, city, industry, lender or "
                        "headcount. Covers loans of $150,000 and more."
                    ),
                    input_model=PppSearch,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"loans.search", "loans.rank", "ppp_loans.search"}

    async def get(self, url: str, headers: dict[str, str] | None = None) -> HttpResult:
        result = await self._http.get(
            url, allowed_hosts=(HOST,), headers=headers, timeout_seconds=_TIMEOUT_SECONDS
        )
        ensure_success(result, provider="The SBA")
        return result

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if self.kept_bytes > _KEPT_BYTES:
            self.blocks, self.kept_bytes = Memory(), 0
        try:
            if isinstance(options, PppSearch):
                return await self._ppp(options)
            return await self._loans(cast("LoanSearch | LoanRank", options))
        finally:
            free_memory()

    async def _opened(self, file: _File) -> _SortedFile:
        key, starts = ("ApprovalDate", _LOAN_ROW)
        if file.program == "PPP":
            key, starts = ("BorrowerState", _PPP_ROW)
        return await self.memory.remember(
            f"open {file.url}", lambda: _SortedFile(self, file, key, starts).open()
        )

    async def _loan_files(self) -> list[_File]:
        files = []
        for found in _LOAN_LINK.finditer((await self.get(_LOAN_PAGE)).text):
            link, program, first, last, stamp = found.groups()
            as_of = datetime.strptime(stamp, "%y%m%d").date().isoformat()
            files.append(
                _File(
                    program="7(a)" if program == "7a" else program,
                    url=urljoin(_LOAN_PAGE, html.unescape(link)),
                    # The federal fiscal year 2020 starts in October 2019.
                    first=f"{int(first) - 1}-10-01",
                    last=f"{last}-09-30" if last else as_of,
                    as_of=as_of,
                )
            )
        if {file.program for file in files} != {"7(a)", "504"}:
            raise UpstreamError(f"{_LOAN_PAGE} no longer lists the 7(a) and 504 loan files")
        files.sort(key=lambda file: (file.program, file.first))
        for file, after in pairwise(files):
            if file.program == after.program and file.last[:4] != after.first[:4]:
                raise UpstreamError(f"{_LOAN_PAGE} lists no file after {file.last}")
        return files

    async def _loans(self, options: LoanSearch | LoanRank) -> AdapterResult:
        files = await self.memory.remember("loan files", self._loan_files)
        if options.program:
            wanted = "7(a)" if options.program == "7a" else options.program
            files = [file for file in files if file.program == wanted]
        company = isinstance(options, LoanSearch) and options.company is not None
        newest = date.fromisoformat(max(file.last for file in files))
        oldest = date.fromisoformat(min(file.first for file in files))
        to = min(options.approved_to or newest, newest)
        years = _MAX_YEARS if company else 1
        since = max(options.approved_from or _years_before(to, years), oldest)
        if since < _years_before(to, _MAX_YEARS):
            raise InvalidOptions("One call covers at most 7 years. Set a shorter period")
        low, high = since.isoformat(), to.isoformat()
        chosen = [file for file in files if file.first <= high and low <= file.last]
        opened = await asyncio.gather(*(self._opened(file) for file in chosen))
        parts = await asyncio.gather(*(file.part(low, high) for file in opened))
        notes = [f"Loans approved from {low} to {high} were read."] if low <= high else []
        if max(options.approved_from or to, options.approved_to or to) > newest:
            notes.append(f"The files stop at {newest}, so a newer loan is not in them yet.")
        if min(options.approved_from or to, options.approved_to or to) < oldest:
            notes.append(f"The files start at {oldest}, so an older loan is not in them.")
        if low <= high and company and not options.approved_from:
            notes.append("Set approved_from and approved_to to look at earlier years.")
        elif low <= high and not options.approved_from:
            notes.append("That is 12 months. Set approved_from to look further back.")
        scan = self._scan_rank if isinstance(options, LoanRank) else self._scan_search
        data, items, page = await self._scan(scan, list(parts), options, low, high, notes)
        if low <= high:
            data["period"] = {"from": low, "to": high}
        data["as_of"] = max(file.as_of for file in files)
        data["note"] = " ".join([*notes, _LOAN_NOTE])
        return AdapterResult(
            data=data,
            primitives=items,
            source_urls=[_LOAN_PAGE, *(file.url for file in chosen)],
            page=page,
        )

    async def _ppp(self, options: PppSearch) -> AdapterResult:
        async def link() -> _File:
            found = _PPP_LINK.search((await self.get(_PPP_PAGE)).text)
            if not found:
                raise UpstreamError(f"{_PPP_PAGE} no longer lists the file of loans over $150,000")
            as_of = datetime.strptime(found[2], "%y%m%d").date().isoformat()
            return _File("PPP", urljoin(_PPP_PAGE, html.unescape(found[1])), "", "", as_of)

        file = await self.memory.remember("ppp file", link)
        part = await (await self._opened(file)).part(options.state, options.state)
        notes = [f"The loans in {options.state} from the PPP file of {file.as_of} were read."]
        data, items, page = await self._scan(
            self._scan_search, [part], options, options.state, options.state, notes
        )
        data["as_of"] = file.as_of
        data["note"] = " ".join([*notes, _PPP_NOTE])
        return AdapterResult(
            data=data, primitives=items, source_urls=[_PPP_PAGE, file.url], page=page
        )

    async def _scan(
        self,
        scan: Callable[..., tuple[dict[str, JsonValue], list[Primitive], Page, _Tally]],
        parts: list[_Part],
        options: _Filters,
        low: str,
        high: str,
        notes: list[str],
    ) -> tuple[dict[str, JsonValue], list[Primitive], Page]:
        """Run one scan and add what a reader has to know about it to the notes."""
        data, items, page, tally = await asyncio.to_thread(scan, parts, options, low, high)
        if (typed := options.franchise) and not tally.passed["franchise"]:
            # Crumbl Cookies is listed as Crumbl.
            if shorter := _inside(typed, tally.seen["franchise"]):
                options = options.model_copy(update={"franchise": shorter[0]})
                notes.append(f"No loan names the brand {typed}, so {shorter[0]} was used.")
                data, items, page, tally = await asyncio.to_thread(scan, parts, options, low, high)
        if isinstance(options, _LoanFilters) and tally.read and not tally.found:
            await asyncio.to_thread(_check_labels, parts, options, low, high)
        if parts:
            notes += _why(options, tally, _tests(options, parts[0].at, parts[0].file.program))
        notes += cast("list[str]", data.pop("notes"))
        return data, items, page

    @staticmethod
    def _next(offset: int, count: int, total: int, notes: list[str]) -> str | None:
        end = offset + count
        if count and _MAX_OFFSET < end < total:
            notes.append(
                f"Rows after {end:,} cannot be paged to. Add a city, industry or amount to see "
                "them."
            )
            return None
        return str(end) if count and end < total else None

    def _scan_search(
        self, parts: list[_Part], options: LoanSearch | PppSearch, low: str, high: str
    ) -> tuple[dict[str, JsonValue], list[Primitive], Page, _Tally]:
        ppp = isinstance(options, PppSearch)
        amount = "CurrentApprovalAmount" if ppp else "GrossApproval"
        people = "JobsReported" if ppp else "JobsSupported"
        tally = _Tally()

        def order(item: tuple[_Part, Row]) -> tuple[Any, ...]:
            part, row = item
            day = row[part.at["DateApproved" if ppp else "ApprovalDate"]]
            day = f"{day[6:]}{day[:5]}" if ppp else day
            money = _number(row[part.at[amount]]) or 0
            count = _number(row[part.at[people]]) or 0
            return {
                "newest": (day, money),
                "largest": (money, day),
                "most_jobs": (count, money, day),
                "most_employees": (count, money, day),
            }[options.sort]

        # Only the best rows are kept, so a wide search needs little memory.
        best = heapq.nlargest(
            options.offset + options.limit, _matching(parts, options, tally, low, high), key=order
        )[options.offset :]
        rows = [(_ppp_loan if ppp else _loan)(part, row) for part, row in best]
        notes: list[str] = []
        more = self._next(options.offset, len(rows), tally.found, notes)
        if tally.found and not rows:
            notes.append(f"offset is past the last of {tally.found:,} loans.")
        data: dict[str, JsonValue] = {
            "loans": cast("list[JsonValue]", rows),
            "count": len(rows),
            "total": tally.found,
            "total_amount": round(tally.amount, 2),
            "total_employees_reported" if ppp else "total_jobs_supported": int(tally.people),
            **self._names(tally),
            "notes": cast("list[JsonValue]", notes),
        }
        return data, self._awards(rows), Page(total=tally.found, next_cursor=more), tally

    @staticmethod
    def _names(tally: _Tally) -> dict[str, JsonValue]:
        """The published names behind a typed lender, brand or industry, with loans for each."""
        if not tally.matched:
            return {}
        return {
            "names_matched": {
                label: {name: count for name, count in names.most_common(_MAX_NAMES)}
                for label, names in tally.matched.items()
            }
        }

    def _scan_rank(
        self, parts: list[_Part], options: LoanRank, low: str, high: str
    ) -> tuple[dict[str, JsonValue], list[Primitive], Page, _Tally]:
        tally = _Tally()
        groups: dict[tuple[str, ...], _GroupTotal] = defaultdict(_GroupTotal)
        columns, keys = _GROUPS[options.group_by], _GROUP_KEYS[options.group_by]
        # The bank beside a 504 loan lends its own amount.
        bank = options.group_by == "first_mortgage_bank"
        lender = options.group_by == "lender"
        spelling = _known_lender if lender or bank else _known_spelling
        blank = 0
        for part, row in _matching(parts, options, tally, low, high):
            at = part.at
            cells = [str(_value("", row[at[c]]) or "") for c in columns if c in at]
            if not cells or not cells[0] or cells[0] == "TEMPORARY FRANCHISES":
                blank += 1
                continue
            # An industry keeps one code while its name is spelled in several ways.
            key = cells[:1] if options.group_by == "industry" else map(spelling, cells)
            group = groups[tuple(key)]
            if row[at["ApprovalDate"]] >= group.newest:
                group.newest = row[at["ApprovalDate"]]
                group.shown = dict(zip(keys, cells, strict=True))
                if lender:
                    group.shown["lender_id"] = row[at["LocationID"]] or None
            if lender and "BankFDICNumber" in at:  # The 504 files do not have this number.
                group.fdic = row[at["BankFDICNumber"]] or None
            group.loans += 1
            group.programs[part.file.program] += 1
            sba_amount = _number(row[at["GrossApproval"]]) or 0
            group.sba_amount += sba_amount
            group.amount += (_number(row[at["ThirdPartyDollars"]]) or 0) if bank else sba_amount
            group.jobs += _number(row[at["JobsSupported"]]) or 0
            group.charged_off += _STATUSES.get(row[at["LoanStatus"]]) == "charged_off"
        order = {
            "loans": lambda g: (g.loans, g.amount),
            "amount": lambda g: (g.amount, g.loans),
            "jobs": lambda g: (g.jobs, g.loans),
        }[options.sort]
        ranked = sorted(groups.values(), key=order, reverse=True)
        rows: list[dict[str, JsonValue]] = [
            {
                "rank": rank,
                **group.shown,
                "loans": group.loans,
                **(
                    {
                        "lender_fdic_number": group.fdic,
                        "loans_by_program": dict(group.programs),
                    }
                    if lender
                    else {}
                ),
                "percent_of_loans": round(100 * group.loans / tally.found, 2),
                "total_amount": round(group.amount, 2),
                "average_amount": round(group.amount / group.loans),
                **({"sba_504_amount": round(group.sba_amount, 2)} if bank else {}),
                "jobs_supported": int(group.jobs),
                "charged_off_loans": group.charged_off,
                "newest_approval_date": group.newest,
            }
            for rank, group in islice(
                enumerate(ranked, 1), options.offset, options.offset + options.limit
            )
        ]
        label = options.group_by.replace("_", " ")
        notes: list[str] = []
        more = self._next(options.offset, len(rows), len(ranked), notes)
        if bank:
            notes.append(
                "total_amount is what the bank lent beside the 504 loan. sba_504_amount is the "
                "development company's part."
            )
        if blank:
            notes.append(f"{blank:,} of the loans that fit name no {label} and are not ranked.")
        if options.group_by == "franchise":
            notes.append("A brand can be spelled in several ways and then has several rows.")
        if ranked and not rows:
            notes.append(f"offset is past the last of {len(ranked):,} groups.")
        data: dict[str, JsonValue] = {
            "group_by": options.group_by,
            "groups": cast("list[JsonValue]", rows),
            "count": len(rows),
            "total": len(ranked),
            "loans_that_fit": tally.found,
            "total_amount": round(tally.amount, 2),
            **self._names(tally),
            "notes": cast("list[JsonValue]", notes),
        }
        if bank:
            data["total_amount"] = round(sum(group.amount for group in ranked), 2)
            data["sba_504_amount"] = round(tally.amount, 2)
        items: list[Primitive] = [
            Observation(
                id=f"{self.provider_id}:{options.group_by}:{low}:{high}:"
                + ":".join(str(row[key]) for key in keys),
                provider=self.provider_id,
                title=f"{row[keys[-1] if options.group_by == 'industry' else keys[0]]}: "
                f"{row['loans']:,} SBA loans",
                url=_LOAN_PAGE,
                metric="sba_loans",
                value=row["loans"],
                unit="loans",
                dimensions={"from": low, "to": high, "group_by": options.group_by},
                attributes=row,
            )
            for row in rows
        ]
        return data, items, Page(total=len(ranked), next_cursor=more), tally

    def _awards(self, rows: list[dict[str, JsonValue]]) -> list[Primitive]:
        items: list[Primitive] = []
        used: Counter[str] = Counter()
        for facts in rows:
            day = str(facts.get("approval_date") or facts.get("loan_date"))
            # A 7(a) or 504 loan has no published number, so its own facts name it.
            known = [facts[key] for key in ("borrower_name", "street", "zip", "loan_amount")]
            unique = str(facts.get("loan_number") or "") or (
                f"{day}:{sha256(repr(known).encode()).hexdigest()[:12]}"
            )
            used[unique] += 1
            again = f":{used[unique]}" if used[unique] > 1 else ""
            place = ", ".join(str(facts[key]) for key in ("city", "state") if facts[key])
            amount = cast("float | None", facts["loan_amount"])
            money = "" if amount is None else f" of ${amount:,.0f}"
            items.append(
                Award(
                    id=f"{self.provider_id}:{facts['program']}:{unique}{again}",
                    provider=self.provider_id,
                    title=f"{facts['borrower_name']}, {facts['program']} loan{money}",
                    summary=f"Approved {day} through {facts['lender']}",
                    url=_PPP_PAGE if facts["program"] == "PPP" else _LOAN_PAGE,
                    recipient_name=str(facts["borrower_name"]),
                    recipient_location=place or None,
                    amount=amount,
                    currency="USD",
                    awarding_agency=_AGENCY,
                    start_date=datetime.fromisoformat(f"{day}T00:00:00+00:00"),
                    attributes=facts,
                )
            )
        return items


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [SbaLoansAdapter(settings, http)]
