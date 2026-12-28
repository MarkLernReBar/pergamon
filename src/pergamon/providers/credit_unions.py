"""US credit unions, from the quarterly call reports on ncua.gov.

Every credit union files a call report with the National Credit Union Administration (NCUA) after
each quarter. The NCUA posts all of them as one ZIP file of about 8 MB, some ten weeks later. There
is no search API and the site ignores byte ranges, so each quarter is read whole and once a day.

A ZIP file holds tables of account codes. ``AcctDesc.txt`` in the same file says what each code
means. The codes here were checked against it. A credit union keeps its ``JOIN_NUMBER`` when it
changes its name or its charter number, so that number links the quarters.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import unicodedata
import zipfile
import zlib
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from difflib import get_close_matches
from itertools import accumulate
from typing import Annotated, Literal, cast

from pydantic import AfterValidator, BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, note_unread
from pergamon.primitives import Event, Organization, Person, Place, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, free_memory, read_file
from pergamon.providers.utils import site_fields

HOST = "ncua.gov"
_FILES = f"https://{HOST}/files/publications/analysis/call-report-data-"
_HOMEPAGE = f"https://{HOST}/analysis/credit-union-corporate-call-report-data/quarterly-data"
_FIRST_QUARTER = "2016-03"
_MAX_FILE_BYTES = 40_000_000
_MAX_MEMBER_BYTES = 60_000_000
_CACHE_SECONDS = 86_400
_KEPT_FILES = 3
_KEPT_TABLES = 14
_BRANCHES = "CREDIT UNION BRANCH INFORMATION.TXT"
_ATMS = "ATM LOCATIONS.TXT"

_STATES = US_STATES | {"puerto rico": "PR", "guam": "GU", "virgin islands": "VI"}
_STATE_NAMES = {code: name for name, code in _STATES.items()}

# The published code behind each number, by group. Every amount is in dollars.
_NUMBERS: dict[str, dict[str, str]] = {
    "size": {
        "total_assets_usd": "010",
        "deposits_usd": "018",
        "loans_usd": "025B",
        "members": "083",
        "potential_members": "084",
        "deposit_accounts": "460",
        "loan_count": "025A",
        "employees_full_time": "564A",
        "employees_part_time": "564B",
        "branches": "566",
        "net_worth_usd": "997",
        "borrowings_usd": "860C",
        "cash_and_deposits_elsewhere_usd": "AS0009",
        "investment_securities_usd": "AS0013",
        "land_and_building_usd": "007",
    },
    "income_year_to_date": {
        "interest_income_usd": "115",
        "non_interest_income_usd": "117",
        "fee_income_usd": "131",
        "interest_expense_usd": "350",
        "operating_expense_usd": "671",
        "net_income_usd": "661A",
    },
    "spending_year_to_date": {
        "pay_and_benefits_usd": "210",
        "office_operations_usd": "260",
        "office_occupancy_usd": "250",
        "advertising_and_promotion_usd": "270",
        "professional_and_outside_services_usd": "290",
        "loan_servicing_usd": "280",
        "travel_and_conferences_usd": "230",
    },
    # These parts add up to loans_usd.
    "loan_mix": {
        "new_vehicle_usd": "385",
        "used_vehicle_usd": "370",
        "first_mortgage_usd": "703A",
        "second_mortgage_and_home_equity_usd": "386A",
        "other_real_estate_usd": "386B",
        "commercial_real_estate_usd": "718A5",
        "other_commercial_usd": "400P",
        "credit_card_usd": "396",
        "other_unsecured_usd": "397",
        "payday_alternative_usd": "397A",
        "private_student_usd": "698A",
        "other_secured_usd": "698C",
        "leases_usd": "002",
    },
    "lending": {
        "loans_granted_year_to_date": "031A",
        "loans_granted_year_to_date_usd": "031B",
        "indirect_loans_usd": "618A",
        "mortgages_sold_year_to_date_usd": "736",
        "mortgages_serviced_for_others_usd": "779A",
        "participation_loans_bought_usd": "691L",
        "sba_commercial_loans_usd": "691C1",
    },
    # These parts add up to deposits_usd.
    "deposit_mix": {
        "checking_usd": "902",
        "regular_savings_usd": "657",
        "money_market_usd": "911",
        "certificates_usd": "908C",
        "retirement_accounts_usd": "906C",
        "other_shares_usd": "630",
        "non_member_deposits_usd": "880",
    },
    "loan_health": {
        "delinquent_loans_usd": "041B",
        "delinquent_loan_count": "041A",
        "charged_off_year_to_date_usd": "550",
        "recovered_year_to_date_usd": "551",
        "repossessed_assets_usd": "798A",
        "uninsured_deposits_usd": "068A",
    },
}
# Published as 905 for 9.05 percent.
_RATES = {
    "credit_card": "521",
    "other_unsecured": "522",
    "new_vehicle": "523",
    "used_vehicle": "524",
    "first_mortgage": "563A",
    "second_mortgage_and_home_equity": "562A",
    "commercial_real_estate": "525",
    "other_commercial": "526",
}
_SERVICES = {
    "online_banking": "PI0009",
    "mobile_app": "PI0008",
    "mobile_payments": "887V",
    "bill_payment": "887J",
    "person_to_person_payments": "PI0011",
    "external_transfers": "887S",
    "remote_deposit_capture": "887U",
    "e_statements": "887R",
    "e_signatures": "887P",
    "account_aggregation": "887M",
    "online_membership_application": "887A",
    "online_loan_application": "887B",
    "online_account_opening": "887E",
    "online_loan_payments": "887F",
    "point_of_sale_processing": "PI0012",
    "shared_branch_network": "PP0058",
    "surcharge_free_atm_network": "PP0034",
    "fintech_partners": "PP0037",
    "mortgage_processing": "879G",
    "approved_mortgage_seller": "879H",
    "brokered_deposits": "879T",
    "international_remittances": "879V",
    "low_cost_wire_transfers": "879W",
    "payday_alternative_loans": "879D9",
    "credit_builder": "879D1",
    "credit_repair": "879B6",
    "first_time_homebuyer_program": "879B4",
    "financial_counseling": "879B1",
    "financial_education": "879B2",
    "online_financial_literacy": "879B7",
    "financial_literacy_workshops": "879B3",
    "free_checking": "879A4",
    "free_bill_payer": "879C2",
    "free_tax_preparation": "879C3",
    "student_scholarships": "879C4",
    "bilingual_services": "879C1",
    "custodial_accounts_for_minors": "PP0032",
    "elementary_school_branches": "PP0026",
    "middle_school_branches": "PP0028",
    "high_school_branches": "PP0030",
}
_FINTECH_USES = {
    "auto_lending": "PP0038",
    "mortgage_lending": "PP0039",
    "secured_personal_loans": "PP0040",
    "unsecured_personal_loans": "PP0041",
    "finding_new_members": "PP0042",
    "finding_deposits": "PP0043",
    "buying_participation_loans": "PP0044",
    "person_to_person_payments": "PP0045",
    "trading_investment_securities": "PP0046",
    "communication": "PP0047",
    "other": "PP0048",
}
_VENDORS = {
    "atm_network": "ACCT_PP0035",
    "shared_branch_network": "ACCT_PP0036",
    "bond_insurer": "BONDPROVIDER",
    "extra_deposit_insurer": "ACCT_876",
}
_PEOPLE = {
    "Manager or chief executive": "CEO",
    "Chair of the board": "PRESIDENT",
    "Prepared the call report": "PREPARER",
    "Certified the call report": "CERTIFIEDBY",
}
_MINORITY = {
    "board": "BOARD",
    "current_members": "CURMEM",
    "people_who_can_join": "FOM",
}
_ORIGINS = {
    "ASIANAMERICAN": "Asian American",
    "BLACKAMERICAN": "Black American",
    "HISPANICAMERICAN": "Hispanic American",
    "NATIVEAMERICAN": "Native American",
}
# Companies that sell core systems or data processing to credit unions, and how the names of sites
# in the branch file spell them. That file is the only place where they appear.
_SYSTEM_COMPANIES = {
    "Fiserv": r"FI ?SERV|^P(?:OR|RO)TICO|^CUSA\b|INTEGRASYS|^INTGERSYS|^XP SYSTEMS",
    "Jack Henry (Symitar)": r"JACK HENRY|SYMITAR|^OUTLINK",
    "Sharetec (Bradford-Scott)": r"SHARETEC|BRADFORD ?SCOTT",
    "DedaSphere (VisiFi, EPL, Share One)": r"DEDA ?SPHERE|VISIFI|^EPL\b|^SHARE ?ONE\b",
    "FedComp": r"FED ?COMP\b",
    "CompuSource Systems": r"COMPU ?SOURCE",
    "Computer Marketing Corporation (CMC Flex)": r"\bCMC\b|^COMPUTER MARKETING|^FLEX CREDIT",
    "CU*Answers": r"^CU ?ANSWERS|\bCUA$",
    "CU*NorthWest": r"^CU ?NORTHWEST",
    "CU*South": r"^CU ?SOUTH\b",
    "CU Centric": r"^CU ?CENTRIC",
    "CUProdigy": r"^CU ?PRODIGY",
    "CU Interface": r"^CU INTERFACE",
    "Corelation": r"CORELATION",
    "Finastra": r"FINASTRA",
    "FIS": r"^FIS\b|^FIDELITY (?:NATIONAL )?INFORMATION",
    "COCC": r"\bCOCC\b",
    "Synergent": r"SYNERGENT",
    "Member Driven Technologies": r"^MEMBER DRIVEN? TECH|^MDT\b",
    "AMI Information Systems": r"^AMI(?: INC| INFORMATION.*)?$",
    "Commercial Business Systems": r"^COMMER\w+ BUSINESS SYSTEMS|^CBS$",
    "Data Systems of Texas": r"^DATA SYSTEMS OF TEXAS",
    "Enhanced Software Products": r"^ENHANCED SOFTWARE",
    "Apex Data Systems": r"^APEX DATA",
    "CSPI (Aurora)": r"\bCSPI\b|^AURORA ADVANTAGE",
    "Systronics": r"^SYSTRONI",
    "Total One": r"^TOTAL ONE\b",
    "GBS": r"^GBS$",
}
_COMPANY = re.compile("|".join(f"({pattern})" for pattern in _SYSTEM_COMPANIES.values()))
# The meanings below are in FOICUDES.txt and Report1.txt.
_CHARTERS = {
    "1": "federal",
    "2": "state_insured",
    "3": "state_not_federally_insured",
}
_TREND = (
    "CU_NUMBER CU_TYPE CU_NAME CITY STATE CEO CEO_F CEO_M ACCT_010 ACCT_018 ACCT_025B ACCT_041B "
    "ACCT_083 ACCT_564A ACCT_564B ACCT_566 ACCT_661A ACCT_998 ACCT_658A"
).split()
_LATEST = [
    *_TREND,
    *(
        "RSSD CHARTERSTATE ZIP_CODE STREET ATTENTION_OF YEAR_OPENED LIMITED_INC ISMDI TOM_CODE "
        "PHONE EXTENSION ACCT_891 ACCT_566B"
    ).split(),
    *_VENDORS.values(),
    *(f"ACCT_{code}" for code in _SERVICES.values()),
]
# These came later or can be missing in an old file.
_NEEDED = {"CU_NUMBER", "CU_NAME", *(name for name in _TREND if name.startswith("ACCT_"))}

_NOTE = (
    "Each credit union files these facts itself. Amounts are in US dollars. Income is for the "
    "calendar year so far, not for one quarter. The NCUA leaves Federal Credit Union out of most "
    "names. The address is where its mail goes and can be a post office box."
)
_CORE_NOTE = (
    "The NCUA has no field for the core banking system. Some credit unions list a site of a "
    "software or data processing company, often a place for records or backup. vendor_sites shows "
    "those sites. They are a clue and no proof of the core system."
)
_PEOPLE_NOTE = (
    "Names of people are as the credit union reported them for its official report. They are "
    "personal data and may be out of date."
)
_SMALL_NOTE = "This credit union reports no paid staff. Its address and phone may be personal."

_SITE_NOTE = "The NCUA keeps 35 characters of an address, so the end of this one is missing."

_KIND = re.compile(r"\b(?:FEDERAL )?(?:CREDIT UNION|CU)\b|\bFCU\b")
_SMALL_WORDS = frozenset("THE OF AND INC FEDERAL".split())
_SAME_WORDS = {
    "SAINT": "ST",
    "MOUNT": "MT",
    "FORT": "FT",
    "1ST": "FIRST",
    "2ND": "SECOND",
    "3RD": "THIRD",
    "5TH": "FIFTH",
    "1": "ONE",
    "2": "TWO",
    "3": "THREE",
    "4": "FOUR",
    "5": "FIVE",
    "ASSN": "ASSOCIATION",
    "EMPL": "EMPLOYEES",
    "EMP": "EMPLOYEES",
    "EMPLS": "EMPLOYEES",
}

_COUNTY_WORDS = (["COUNTY"], ["CO"], ["PARISH"], ["BOROUGH"])

Sort = Literal[
    "assets",
    "members",
    "loans",
    "deposits",
    "employees",
    "branches",
    "asset_growth",
    "member_growth",
    "loan_growth",
    "delinquency",
    "net_worth_ratio",
    "net_income",
]
Change = Literal["merged_or_closed", "new", "renamed", "new_chief_executive", "charter_changed"]
Row = dict[str, str]
Table = dict[str, Row]


def _service(value: str) -> str:
    if value not in _SERVICES:
        raise ValueError(f"Use one of: {', '.join(_SERVICES)}")
    return value


Service = Annotated[
    str, AfterValidator(_service), Field(json_schema_extra={"enum": list(_SERVICES)})
]


def _state(value: str | None) -> str | None:
    if not value:
        return None
    plain = " ".join(re.findall(r"[a-z]+", value.casefold().replace(".", "")))
    code = _STATES.get(plain, plain.upper())
    if code not in _STATE_NAMES:
        raise ValueError("Use a US state or territory such as Texas, TX or PR")
    return code


def _split_state(data: dict[str, object], key: str) -> dict[str, object]:
    """Read Austin, TX as a city and a state. A state code needs no comma, as in Washington DC."""
    text = " ".join(str(data.get(key) or "").split())
    place, _, state = text.rpartition("," if "," in text else " ")
    # Travis Co is a county and not a place in Colorado.
    codes = _STATE_NAMES.keys() - ({"CO"} if key == "county" else set())
    if not place or ("," not in text and state.upper() not in codes):
        return data
    if data.get("state") and _state(str(data["state"])) != _state(state):
        raise ValueError(f"{key} and state name two different states")
    return {**data, key: place, "state": state}


def _readable(value: str | None) -> str | None:
    if value is not None and not _joined(value):
        raise ValueError("Use a name with letters from A to Z or digits")
    return value


class _Place(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: str | None = Field(
        default=None, min_length=2, max_length=30, description="State, such as Texas or TX."
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City, such as St. Louis or St. Louis, MO.",
    )
    zip: str | None = Field(
        default=None,
        pattern=r"^\d{3,5}(-\d{4})?$",
        description="ZIP code, or its first 3 or 4 digits.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=30_000, description="Rows to skip, for paging.")

    @model_validator(mode="before")
    @classmethod
    def _city_with_state(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        return _split_state(_split_state(data, "city"), "county")

    _known_state = field_validator("state")(_state)
    _known_city = field_validator("city")(_readable)


class InstitutionSearch(_Place):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the official or trade name, such as Navy Federal or PenFed.",
    )
    charter_type: Literal["federal", "state_insured", "state_not_federally_insured"] | None = Field(
        default=None, description="Who chartered it and whether the NCUA insures it."
    )
    min_assets_usd: int | None = Field(default=None, ge=0, le=10**13, description="In dollars.")
    max_assets_usd: int | None = Field(default=None, ge=0, le=10**13, description="In dollars.")
    min_members: int | None = Field(default=None, ge=0, le=10**9, description="Current members.")
    max_members: int | None = Field(default=None, ge=0, le=10**9, description="Current members.")
    min_employees: int | None = Field(
        default=None, ge=0, le=10**6, description="Full-time and part-time staff together."
    )
    max_employees: int | None = Field(
        default=None, ge=0, le=10**6, description="Full-time and part-time staff together."
    )
    min_branches: int | None = Field(
        default=None, ge=0, le=10**5, description="Branches it reports."
    )
    max_branches: int | None = Field(
        default=None, ge=0, le=10**5, description="Branches it reports."
    )
    min_asset_growth_percent: float | None = Field(
        default=None,
        ge=-100,
        le=100_000,
        description="Growth in assets against the same quarter a year before.",
    )
    max_asset_growth_percent: float | None = Field(
        default=None,
        ge=-100,
        le=100_000,
        description="Set to 0 to find credit unions whose assets shrank or stood still.",
    )
    min_member_growth_percent: float | None = Field(
        default=None,
        ge=-100,
        le=100_000,
        description="Growth in members against the same quarter a year before.",
    )
    max_member_growth_percent: float | None = Field(
        default=None,
        ge=-100,
        le=100_000,
        description="Set to 0 to find credit unions that lost members or gained none.",
    )
    offers: list[Service] = Field(
        default_factory=list, max_length=10, description="Services it must report offering."
    )
    lacks: list[Service] = Field(
        default_factory=list,
        max_length=10,
        description="Services it must report not offering, such as mobile_app.",
    )
    vendor: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "Name of its ATM network, shared branch network, bond insurer or extra deposit "
            "insurer, such as Velera, or of a core system company whose site it lists, such as "
            "Symitar or Corelation."
        ),
    )
    adding_branches: bool | None = Field(
        default=None,
        description="Whether it plans a new or bigger branch in the next 12 months.",
    )
    low_income: bool | None = Field(
        default=None, description="Whether the NCUA lists it as a low-income credit union."
    )
    minority_institution: bool | None = Field(
        default=None, description="Whether it is a minority depository institution."
    )
    sort_by: Sort = Field(default="assets", description="Largest first, unless sort_order is asc.")
    sort_order: Literal["asc", "desc"] = "desc"

    _known_names = field_validator("name", "vendor")(_readable)

    @model_validator(mode="after")
    def _in_order(self) -> InstitutionSearch:
        for low, high in (
            (name, name.replace("min_", "max_"))
            for name in type(self).model_fields
            if name.startswith("min_")
        ):
            bottom, top = getattr(self, low), getattr(self, high)
            if bottom is not None and top is not None and bottom > top:
                raise ValueError(f"{low} is larger than {high}")
        return self


class InstitutionGet(BaseModel, extra="forbid", str_strip_whitespace=True):
    charter_number: int | None = Field(
        default=None, ge=1, le=99_999, description="NCUA charter number, from institutions.search."
    )
    name: str | None = Field(
        default=None, min_length=2, max_length=120, description="Official or trade name."
    )
    website: str | None = Field(
        default=None,
        min_length=4,
        max_length=200,
        description="Its web address, such as navyfcu.org.",
    )
    state: str | None = Field(
        default=None, min_length=2, max_length=30, description="State, to tell namesakes apart."
    )
    trend_points: int = Field(
        default=5, ge=1, le=12, description="Reports in the trend, the newest included."
    )
    trend_step: Literal["quarter", "year"] = Field(
        default="quarter", description="Time between two points of the trend."
    )
    include_all_accounts: bool = Field(
        default=False,
        description="Add every account it filled in, some 100 to 500 rows with NCUA names.",
    )

    _known_state = field_validator("state")(_state)
    _known_name = field_validator("name")(_readable)

    @model_validator(mode="after")
    def _one_key(self) -> InstitutionGet:
        if sum(key is not None for key in (self.charter_number, self.name, self.website)) != 1:
            raise ValueError("Give one of charter_number, name or website")
        if self.state and not self.name:
            raise ValueError("state only tells namesakes apart. Leave it out or give a name")
        return self


class BranchSearch(_Place):
    credit_union: str | None = Field(
        default=None, min_length=2, max_length=120, description="Official or trade name."
    )
    charter_number: int | None = Field(
        default=None, ge=1, le=99_999, description="NCUA charter number of one credit union."
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="County, such as Travis or Travis County, TX.",
    )
    place_type: Literal["branch", "other_site", "atm"] = Field(
        default="branch",
        description=(
            "Branches that serve members, other sites such as head offices, backup sites and "
            "vendor offices, or the ATMs it reports."
        ),
    )

    _known_union = field_validator("credit_union")(_readable)

    @field_validator("county")
    @classmethod
    def _known_county(cls, value: str | None) -> str | None:
        if value is not None and not _county(value):
            raise ValueError("Give the name of a county, such as Travis")
        return value

    @model_validator(mode="after")
    def _narrowed(self) -> BranchSearch:
        if not any(
            (self.credit_union, self.charter_number, self.state, self.city, self.zip, self.county)
        ):
            raise ValueError("Give a credit_union, charter_number, state, city, county or zip")
        return self


class ChangeSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    change: Change = Field(
        default="merged_or_closed",
        description="What happened between the two quarters.",
    )
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the old or new official name of one credit union.",
    )
    from_quarter: str | None = Field(
        default=None,
        pattern=r"^20\d\d-(03|06|09|12)$",
        description="Last month of the earlier quarter, such as 2025-09. A year before by default.",
    )
    to_quarter: str | None = Field(
        default=None,
        pattern=r"^20\d\d-(03|06|09|12)$",
        description="Last month of the later quarter. The newest one by default.",
    )
    state: str | None = Field(
        default=None, min_length=2, max_length=30, description="State of its mailing address."
    )
    min_assets_usd: int | None = Field(default=None, ge=0, le=10**13, description="In dollars.")
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return, largest first.")
    offset: int = Field(default=0, ge=0, le=10_000, description="Rows to skip, for paging.")

    _known_state = field_validator("state")(_state)
    _known_name = field_validator("name")(_readable)

    @model_validator(mode="after")
    def _quarters(self) -> ChangeSearch:
        for quarter in (self.from_quarter, self.to_quarter):
            if quarter and quarter < _FIRST_QUARTER:
                raise ValueError(f"The files read here start with {_FIRST_QUARTER}")
        if self.from_quarter and self.to_quarter and self.from_quarter >= self.to_quarter:
            raise ValueError("from_quarter must be before to_quarter")
        return self


def _today() -> date:
    return datetime.now(UTC).date()


def _back(quarter: str, quarters: int) -> str:
    """The quarter that many quarters earlier."""
    index = int(quarter[:4]) * 4 + int(quarter[5:]) // 3 - 1 - quarters
    return f"{index // 4}-{index % 4 * 3 + 3:02d}"


def _words(text: str) -> list[str]:
    """Split a name so that St. Mary's, N.Y. and First read the same however they are typed."""
    plain = unicodedata.normalize("NFKD", text).upper()
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    plain = re.sub(r"['\u2019`]", "", plain)
    plain = re.sub(r"\b[A-Z](?:\. ?[A-Z]\b)+\.?", lambda m: re.sub(r"\W", "", m[0]) + " ", plain)
    return [_SAME_WORDS.get(word, word) for word in re.findall(r"[A-Z0-9]+", plain)]


def _core(text: str) -> list[str]:
    """The telling words of a name, without Federal Credit Union and the like."""
    words = _words(text)
    words = _KIND.sub(" ", " ".join(words)).split() or words
    words = [word for word in words if word not in _SMALL_WORDS] or words
    # A is a letter of the name in A T & T, and the whole name in A+.
    around = ["", *words, ""]
    return [
        word
        for index, word in enumerate(words)
        if word != "A" or 1 in (len(around[index]), len(around[index + 2]))
    ] or words


def _readings(text: str) -> list[list[str]]:
    """The words of a typed name, and then the same without Fed, as in Navy Fed."""
    words = _core(text)
    without = [rest for word in words if (rest := word.removesuffix("FED"))]
    return [words] if without in (words, []) else [words, without]


def _holds(name: Sequence[str], typed: str) -> bool:
    """Whether the typed text stands in a name from the start of one word to the end of one."""
    text, ends = "".join(name), set(accumulate((len(part) for part in name), initial=0))
    return any(text.startswith(typed, at) and at + len(typed) in ends for at in ends)


def _hits(word: str, name: Sequence[str]) -> bool:
    """Whether a name has this word, also when one side writes it as two words.

    A word of four letters or more may be the start of a longer one, as in tech for Technology.
    """
    text = "".join(name)
    ends = set(accumulate((len(part) for part in name), initial=0))
    return any(
        text.startswith(word, start) and (len(word) > 3 or start + len(word) in ends)
        for start in ends
    )


def _fits(typed: Sequence[str], name: Sequence[str], place: Sequence[str] = ()) -> bool:
    """Every typed word is in the name, or in the place when the name has another one."""
    pairs = [a + b for a, b in zip(typed, typed[1:], strict=False)]
    in_name = [
        _hits(word, name) or any(_hits(pair, name) for pair in pairs[max(0, index - 1) : index + 1])
        for index, word in enumerate(typed)
    ]
    return any(in_name) and all(
        found or word in place for found, word in zip(in_name, typed, strict=True)
    )


def _joined(text: str) -> str:
    return "".join(_words(text))


def _county(text: str) -> str:
    words = _words(text)
    return "".join(words[:-1] if words[-1:] in _COUNTY_WORDS else words)


def _domain(text: str) -> str:
    host = re.split(r"[/\s]", re.sub(r"^(https?:/*)?", "", text.strip().casefold()))[0]
    return host.split("@")[-1].removeprefix("www.").strip(" .")


def _site_name(website: str) -> str:
    """The name inside a web address, so that BECU finds becu.org."""
    return _domain(website).split(".")[0].replace("-", "").upper()


def _number(value: str | None) -> int | float | None:
    try:
        number = float(value or "")
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def _amount(row: Row, code: str) -> int | float | None:
    return _number(row.get(f"ACCT_{code}"))


def _flag(value: str | None) -> bool | None:
    return {"1": True, "0": False, "True": True, "False": False}.get((value or "").strip())


def _text(value: str | None) -> str | None:
    text = " ".join((value or "").split())
    return None if text in ("", "0") else text


def _percent(part: float | None, whole: float | None, digits: int = 2) -> float | None:
    return round(100 * part / whole, digits) if part is not None and whole else None


def _growth(now: float | None, before: float | None) -> float | None:
    return None if now is None or before is None else _percent(now - before, before, 1)


def _hundredths(value: str | None) -> float | None:
    """1152 is published for 11.52 percent."""
    number = _number(value)
    return None if number is None else round(number / 100, 2)


def _day(value: str | None) -> str | None:
    found = re.match(r"(\d\d?)/(\d\d?)/(\d{4})\b", value or "")
    day = f"{found[3]}-{int(found[1]):02d}-{int(found[2]):02d}" if found else None
    # The NCUA fills an unknown date with the first day of 1900.
    return None if day == "1900-01-01" else day


def _month(value: str | None) -> str | None:
    """122025 is published for December 2025."""
    found = re.fullmatch(r"(\d\d?)(\d{4})", (value or "").strip())
    return f"{found[2]}-{int(found[1]):02d}" if found else None


def _phone(value: str | None, extension: str | None = None) -> str | None:
    digits = _text(value)
    if digits and re.fullmatch(r"\d{10}", digits):
        digits = f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return f"{digits} ext. {ext}" if digits and (ext := _text(extension)) else digits


def _person(row: Row, column: str) -> str | None:
    parts = (row.get(f"{column}_F"), row.get(f"{column}_M"), row.get(column))
    return " ".join(part for value in parts if (part := _text(value))) or None


def _assets(row: Row) -> float:
    return _amount(row, "010") or 0


def _staff(row: Row) -> int | float | None:
    counts = [count for code in ("564A", "564B") if (count := _amount(row, code)) is not None]
    return sum(counts) if counts else None


def _cut_site(row: Row) -> bool:
    """Whether the NCUA cut its web address off, unless the first part of it is whole."""
    address = (row.get("ACCT_891") or "").casefold()
    whole = " " in address or address.endswith((".com", ".org", ".net", ".us"))
    return len(address) == 35 and not whole


def _website(row: Row) -> dict[str, JsonValue]:
    printed = _text(row.get("ACCT_891"))
    cut = _cut_site(row)
    site = site_fields(None if cut else printed)
    return {
        "website": site["website"],
        "web_page": site["web_page"],
        "website_as_published": printed if cut else site["website_text"],
        "website_note": _SITE_NOTE if cut else None,
    }


def _has_site(row: Row, domain: str) -> bool:
    site = _domain(row.get("ACCT_891") or "")
    read = _domain(str(_website(row)["website"] or ""))
    return bool(site) and (
        domain in (site, read) or (_cut_site(row) and domain.startswith(site))
    )


def _report_day(quarter: str) -> str:
    return f"{quarter}-{'31' if quarter[5:] in ('03', '12') else '30'}"


def _where(row: Row) -> list[str]:
    """The words of its city and state, which people add to a name."""
    return _words(f"{row['CITY']} {row['STATE']} {_STATE_NAMES.get(row['STATE'], '')}")


@dataclass(frozen=True, slots=True)
class _Archive:
    """The ZIP file of one quarter, still packed."""

    quarter: str
    file: BulkFile

    @property
    def url(self) -> str:
        return f"{_FILES}{self.quarter}.zip"

    @property
    def posted(self) -> str | None:
        return self.file.modified.date().isoformat() if self.file.modified else None

    def open(self) -> tuple[zipfile.ZipFile, dict[str, str]]:
        """The ZIP file and its members by name in capitals. Old files use small letters."""
        packed = zipfile.ZipFile(io.BytesIO(self.file.content))
        if any(info.file_size > _MAX_MEMBER_BYTES for info in packed.infolist()):
            raise UpstreamError(f"The NCUA file for {self.quarter} is larger than expected")
        return packed, {name.upper(): name for name in packed.namelist()}

    def rows(self, member: str, wanted: Iterable[str] | None = None) -> Iterator[Row]:
        """Rows of one member by column name in capitals."""
        packed, names = self.open()
        if member not in names:
            raise UpstreamError(f"The NCUA file for {self.quarter} has no {member}")
        with packed, packed.open(names[member]) as raw:
            reader = csv.reader(io.TextIOWrapper(raw, "cp1252", "replace", newline=""))
            head = [column.strip().upper() for column in next(reader, [])]
            keep = [(i, c) for i, c in enumerate(head) if wanted is None or c in wanted]
            for cells in reader:
                if len(cells) != len(head):
                    raise UpstreamError(f"The NCUA changed the layout of {member}")
                yield {column: cells[index] for index, column in keep}

    def tables(self) -> list[str]:
        """The members with one row for each credit union."""
        return [name for name in self.open()[1] if re.fullmatch(r"(FOICU|FS220[A-Z]?)\.TXT", name)]

    def table(self, columns: Sequence[str]) -> Table:
        """The wanted columns of every credit union, wherever the NCUA keeps them."""
        packed, names = self.open()
        homes: dict[str, set[str]] = defaultdict(set)
        with packed:
            for member in self.tables():
                with packed.open(names[member]) as raw:
                    head = raw.readline().decode("cp1252", "replace").upper()
                found = {c.strip(' "\r\n') for c in head.split(",")}
                for column in found.intersection(columns):
                    if not any(column in taken for taken in homes.values()):
                        homes[member].add(column)
        if missing := sorted(_NEEDED.difference(*homes.values())):
            raise UpstreamError(f"The NCUA file for {self.quarter} has no {', '.join(missing)}")
        out: Table = {}
        for member, wanted in homes.items():
            for row in self.rows(member, {*wanted, "JOIN_NUMBER"}):
                out.setdefault(row.pop("JOIN_NUMBER"), {}).update(row)
        if not all("CU_NAME" in row for row in out.values()) or not out:
            raise UpstreamError(f"The tables of {self.quarter} do not list the same credit unions")
        return out

    def everything(self, join: str, charter: str) -> Row:
        """Every published column of one credit union. Its line is found before it is parsed."""
        packed, names = self.open()
        out: Row = {}
        line = re.compile(rf'^"?{re.escape(charter)}"?,[^\n]*'.encode(), re.M)
        with packed:
            for member in self.tables():
                content = packed.read(names[member])
                head = content[: content.index(b"\n")].decode("cp1252", "replace").upper()
                for found in line.finditer(content):
                    cells = next(csv.reader([found[0].decode("cp1252", "replace").strip()]))
                    columns = next(csv.reader([head.strip()]))
                    row = dict(zip(columns, cells, strict=False))
                    if row.get("JOIN_NUMBER") == join and len(cells) == len(columns):
                        out.update(row)
                        break
                else:
                    raise UpstreamError(f"{member} of {self.quarter} lacks charter {charter}")
        return out

    def trade_names(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = defaultdict(list)
        for row in self.rows("TRADENAMES.TXT"):
            name = _text(row.get("TRADENAME"))
            if name and name.casefold() not in ("none", "n/a", "na"):
                out[row["JOINNUMBER"]].append(name)
        return dict(out)

    def vendor_sites(self) -> dict[str, list[Row]]:
        """The sites that carry the name of a core system company, by credit union."""
        columns = ("SITENAME", "PHYSICALADDRESSCITY", "PHYSICALADDRESSSTATECODE")
        out: dict[str, list[Row]] = defaultdict(list)
        for row in self.rows(_BRANCHES, {*columns, "JOIN_NUMBER"}):
            if (found := _COMPANY.search(" ".join(_words(row["SITENAME"])))) and found.lastindex:
                company = list(_SYSTEM_COMPANIES)[found.lastindex - 1]
                name, city, state = (" ".join(row[column].split()) for column in columns)
                site = {"company": company, "site_name": name, "city": city, "state": state}
                out[row["JOIN_NUMBER"]].append(site)
        return dict(out)


@dataclass(frozen=True, slots=True)
class _Latest:
    archive: _Archive
    table: Table
    trade_names: dict[str, list[str]]
    vendor_sites: dict[str, list[Row]]

    def named(self, typed: str, state: str | None = None) -> tuple[list[str], list[str]]:
        """The credit unions that a name most likely means, and then all that it fits."""
        best: list[str] = []
        fitting: list[str] = []
        for wanted in _readings(typed):
            core = "".join(wanted)
            sites = {name + end for name in (_joined(typed), core) for end in ("", "FCU", "CU")}
            exact, by_site, holding, rest = [], [], [], []
            for join, row in self.table.items():
                if state and row["STATE"] != state:
                    continue
                names = [_core(n) for n in (row["CU_NAME"], *self.trade_names.get(join, []))]
                if any("".join(name) == core for name in names):
                    exact.append(join)
                elif len(core) > 2 and _site_name(row.get("ACCT_891") or "") in sites:
                    by_site.append(join)
                elif any(_holds(name, core) for name in names):
                    holding.append(join)
                elif any(_fits(wanted, name, _where(row)) for name in names):
                    rest.append(join)
            fitting = exact + by_site + holding + rest
            # A web address is a weaker sign than a name. It hides only parts of words, and it
            # stands next to the same name of a smaller credit union.
            top = max((_assets(self.table[join]) for join in exact), default=0)
            larger = [join for join in by_site if _assets(self.table[join]) > top]
            best = exact + larger if exact else by_site + holding if by_site else fitting
            if fitting:
                break
        return best, fitting

    def vendors(self, join: str) -> list[str]:
        """The names of its networks and insurers, and of the companies whose sites it lists."""
        named = [self.table[join].get(column) or "" for column in _VENDORS.values()]
        return named + [
            f"{site[key]}"
            for site in self.vendor_sites.get(join, [])
            for key in ("company", "site_name")
        ]

    def close(self, typed: str) -> str:
        """Names that look like the typed one, for a question that found nothing."""
        names = {
            "".join(_core(name)): f"{name} ({row['STATE']}, charter {row['CU_NUMBER']})"
            for join, row in self.table.items()
            for name in (row["CU_NAME"], *self.trade_names.get(join, []))
        }
        near = get_close_matches("".join(_core(typed)), names, n=5, cutoff=0.7)
        return f" Names that look close: {', '.join(names[key] for key in near)}." if near else ""


def _figures(row: Row) -> dict[str, JsonValue]:
    """The headline numbers of one report."""
    loans, late = _amount(row, "025B"), _amount(row, "041B")
    return {
        "total_assets_usd": _amount(row, "010"),
        "deposits_usd": _amount(row, "018"),
        "loans_usd": loans,
        "members": _amount(row, "083"),
        "employees_full_time": _amount(row, "564A"),
        "employees_part_time": _amount(row, "564B"),
        "branches": _amount(row, "566"),
        "net_worth_ratio_percent": _hundredths(row.get("ACCT_998")),
        "delinquency_percent": _percent(late, loans),
        "net_income_year_to_date_usd": _amount(row, "661A"),
    }


def _against(now: Row, before: Row | None) -> dict[str, JsonValue]:
    """What changed since the same quarter a year before."""
    old = before or {}
    codes = {"asset": "010", "member": "083", "loan": "025B", "deposit": "018"}
    out: dict[str, JsonValue] = {
        f"{name}_growth_percent": _growth(_amount(now, code), _amount(old, code))
        for name, code in codes.items()
    }
    gained = (_amount(now, "658A") or 0) - (_amount(old, "658A") or 0) if before else 0
    return out | {"equity_gained_from_mergers_usd": gained if gained > 0 else None}


def _identity(join: str, row: Row, trade_names: Sequence[str]) -> dict[str, JsonValue]:
    return {
        "charter_number": _number(row["CU_NUMBER"]),
        "name": _text(row["CU_NAME"]),
        "trade_names": list(trade_names),
        "charter_type": _CHARTERS.get(row["CU_TYPE"]),
        "street": _text(row.get("STREET")),
        "city": _text(row["CITY"]),
        "state": _text(row["STATE"]),
        "zip": _text(row.get("ZIP_CODE")),
        "phone": _phone(row.get("PHONE"), row.get("EXTENSION")),
        **_website(row),
        "chief_executive": _person(row, "CEO"),
        "contact_note": _SMALL_NOTE if _staff(row) == 0 else None,
        "year_opened": _number(row.get("YEAR_OPENED")) or None,
        "low_income": _flag(row.get("LIMITED_INC")),
        "minority_institution": _flag(row.get("ISMDI")),
        "plans_new_or_bigger_branch": _flag(row.get("ACCT_566B")),
        "rssd_id": _text(row.get("RSSD")),
        "ncua_join_number": _number(join),
    }


def _vendors(row: Row, sites: Sequence[Row]) -> dict[str, JsonValue]:
    return {
        **{name: _text(row.get(column)) for name, column in _VENDORS.items()},
        "vendor_sites": cast(JsonValue, list(sites)),
    }


def _sells(typed: str, vendor: str) -> bool:
    """A short name such as FIS must be a whole word. A longer one can be part of a word."""
    name, words = _joined(typed), _words(vendor)
    return name in words if len(name) < 4 else name in "".join(words)


def _profile(row: Row, sites: Sequence[Row]) -> dict[str, JsonValue]:
    """The published facts of one credit union in named groups."""
    out: dict[str, JsonValue] = {
        group: {name: _amount(row, code) for name, code in codes.items()}
        for group, codes in _NUMBERS.items()
    }
    income = [_amount(row, code) for code in ("115", "117")]
    loans = _amount(row, "025B")
    year = cast(dict[str, JsonValue], out["income_year_to_date"])
    year["total_income_usd"] = sum(n or 0 for n in income) if any(income) else None
    health = cast(dict[str, JsonValue], out["loan_health"])
    health |= {
        "delinquency_percent": _percent(_amount(row, "041B"), loans),
        "net_worth_ratio_percent": _hundredths(row.get("ACCT_998")),
        "net_worth_class": _text(row.get("ACCT_700")),
    }
    mix = cast(dict[str, JsonValue], out["loan_mix"])
    out["loan_mix_percent"] = {
        name.removesuffix("_usd"): _percent(cast(float, amount), loans, 1)
        for name, amount in mix.items()
        if amount
    }
    out["loan_rates_percent"] = {
        name: rate for name, c in _RATES.items() if (rate := _hundredths(row.get(f"ACCT_{c}")))
    }
    services = {name: _flag(row.get(f"ACCT_{code}")) for name, code in _SERVICES.items()}
    out["services_offered"] = [name for name, offered in services.items() if offered]
    out["services_not_offered"] = [name for name, offered in services.items() if offered is False]
    out["technology_and_partners"] = {
        **_vendors(row, sites),
        "fintech_companies_used_for": [
            use for use, code in _FINTECH_USES.items() if _flag(row.get(f"ACCT_{code}"))
        ],
        "other_online_services": _text(row.get("ACCT_887Z")),
        "federal_home_loan_bank_member": _flag(row.get("ACCT_896")),
        "invested_in_service_organizations_usd": _amount(row, "851"),
    }
    out["people"] = [
        {"role": role, "name": name}
        for role, column in _PEOPLE.items()
        if (name := _person(row, column))
    ]
    out["minority_groups"] = {
        name: [cast(JsonValue, group) for c, group in _ORIGINS.items() if _flag(row.get(start + c))]
        for name, start in _MINORITY.items()
    }
    fips = [_number(row.get(name)) for name in ("STATE_CODE", "COUNTY_CODE")]
    out["registration"] = {
        "attention_of": _text(row.get("ATTENTION_OF")),
        "fax": _phone(row.get("FAX")),
        "charter_state": _text(row.get("CHARTERSTATE")),
        "county_fips": f"{fips[0]:02d}{fips[1]:03d}" if None not in fips else None,
        "congressional_district": _number(row.get("CONG_DIST")),
        "ncua_region": _number(row.get("REGION")),
        "membership_type_code": _text(row.get("TOM_CODE")) or "00",
        "charter_date": _day(row.get("ISSUE_DATE")),
        "insured_since": _day(row.get("INSURED_DATE")),
        "annual_meeting_date": _day(row.get("AM_DATEHELD")),
        "last_audit_month": _month(row.get("ACCT_063")),
        "legal_entity_identifier": _text(row.get("ACCT_PG0001")),
        "report_filed": _day(row.get("UPDATE_DATE")),
    }
    return out


_SORT_FIELDS: dict[Sort, str] = {
    "assets": "total_assets_usd",
    "members": "members",
    "loans": "loans_usd",
    "deposits": "deposits_usd",
    "branches": "branches",
    "asset_growth": "asset_growth_percent",
    "member_growth": "member_growth_percent",
    "loan_growth": "loan_growth_percent",
    "delinquency": "delinquency_percent",
    "net_worth_ratio": "net_worth_ratio_percent",
    "net_income": "net_income_year_to_date_usd",
}


def _size_order(row: Row) -> tuple[float, str]:
    return -_assets(row), row["CU_NAME"]


@dataclass(frozen=True, slots=True)
class _Test:
    label: str
    fits: Callable[[str, Row], bool]


def _between(
    label: str, low: float | None, high: float | None, value: Callable[..., float | None]
) -> list[_Test]:
    if low is None and high is None:
        return []
    bottom, top = float("-inf") if low is None else low, float("inf") if high is None else high

    def fits(join: str, row: Row) -> bool:
        number = value(join, row)
        return number is not None and bottom <= number <= top

    return [_Test(label, fits)]


def _tests(options: InstitutionSearch, latest: _Latest, before: Table) -> list[_Test]:
    """The asked filters in order. The answer tells how many credit unions passed each."""
    tests: list[_Test] = []

    def add(label: str, fits: Callable[[str, Row], bool]) -> None:
        tests.append(_Test(label, fits))

    def grown(code: str) -> Callable[..., float | None]:
        return lambda join, row: _growth(_amount(row, code), _amount(before.get(join, {}), code))

    if options.state:
        add("state", lambda _, row: row["STATE"] == options.state)
    if options.city:
        city = _joined(options.city)
        # The NCUA cuts a city off after 15 letters, as in Colorado Spring.
        add(
            "city",
            lambda _, row: (
                (here := _joined(row["CITY"])) == city
                or (len(row["CITY"]) == 15 and city.startswith(here))
            ),
        )
    if options.zip:
        digits = options.zip[:5]
        add("zip", lambda _, row: row["ZIP_CODE"].startswith(digits))
    if options.name:
        named = set(latest.named(options.name)[1])
        add("name", lambda join, _: join in named)
    if options.charter_type:
        add("charter_type", lambda _, row: _CHARTERS.get(row["CU_TYPE"]) == options.charter_type)
    for label, column, asked in (
        ("low_income", "LIMITED_INC", options.low_income),
        ("minority_institution", "ISMDI", options.minority_institution),
        ("adding_branches", "ACCT_566B", options.adding_branches),
        *(("offers", f"ACCT_{_SERVICES[name]}", True) for name in options.offers),
        *(("lacks", f"ACCT_{_SERVICES[name]}", False) for name in options.lacks),
    ):
        if asked is not None:
            add(label, lambda _, row, c=column, want=asked: _flag(row.get(c)) is want)  # type: ignore[misc]
    if options.vendor:
        vendor = options.vendor
        add("vendor", lambda join, _: any(_sells(vendor, name) for name in latest.vendors(join)))
    o = options
    for label, low, high, value in (
        ("assets", o.min_assets_usd, o.max_assets_usd, lambda _, row: _amount(row, "010")),
        ("members", o.min_members, o.max_members, lambda _, row: _amount(row, "083")),
        ("employees", o.min_employees, o.max_employees, lambda _, row: _staff(row)),
        ("branches", o.min_branches, o.max_branches, lambda _, row: _amount(row, "566")),
        (
            "asset_growth",
            o.min_asset_growth_percent,
            o.max_asset_growth_percent,
            grown("010"),
        ),
        (
            "member_growth",
            o.min_member_growth_percent,
            o.max_member_growth_percent,
            grown("083"),
        ),
    ):
        tests += _between(label, low, high, value)
    return tests


def _new_leader(old: Row, new: Row) -> bool:
    """Whether another person runs it. A first name spelled in another way does not count."""
    last = [_joined(row.get("CEO") or "") for row in (old, new)]
    return bool(all(last)) and last[0] not in last[1] and last[1] not in last[0]


def _changed(change: Change, before: Table, after: Table) -> list[str]:
    both = before.keys() & after.keys()

    def differs(column: str) -> list[str]:
        return [j for j in both if before[j].get(column) != after[j].get(column)]

    if change == "merged_or_closed":
        found = list(before.keys() - after.keys())
    elif change == "new":
        found = list(after.keys() - before.keys())
    elif change == "charter_changed":
        found = differs("CU_NUMBER")
    elif change == "renamed":
        found = [
            join
            for join in differs("CU_NAME")
            if "".join(_core(before[join]["CU_NAME"])) != "".join(_core(after[join]["CU_NAME"]))
        ]
    else:
        found = [join for join in both if _new_leader(before[join], after[join])]
    table = before if change == "merged_or_closed" else after
    return sorted(found, key=lambda join: _size_order(table[join]))


def _address_key(row: Row) -> tuple[str, str] | None:
    street, code = _joined(row["PHYSICALADDRESSLINE1"]), row["PHYSICALADDRESSPOSTALCODE"][:5]
    return (street, code) if street and code.strip() and not street.startswith("POBOX") else None


_ADDRESS_COLUMNS = {
    "JOIN_NUMBER",
    "PHYSICALADDRESSLINE1",
    "PHYSICALADDRESSPOSTALCODE",
    "MEMBERSERVICES",
}


def _serves(row: Row) -> bool:
    """Whether members are served there. Files before 2021 do not say."""
    return row.get("MEMBERSERVICES") != "0"


def _moved_in(old: _Archive, new: _Archive, gone: set[str]) -> dict[str, Counter[str]]:
    """Who now has a branch at an address of a credit union that is gone, and had none before."""
    left: dict[tuple[str, str], str] = {}
    had: set[tuple[tuple[str, str], str]] = set()
    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    offices: set[tuple[str, str]] = set()
    for row in old.rows(_BRANCHES, _ADDRESS_COLUMNS):
        if key := _address_key(row):
            had.add((key, row["JOIN_NUMBER"]))
            owners[key].add(row["JOIN_NUMBER"])
            if row["JOIN_NUMBER"] in gone:
                left[key] = row["JOIN_NUMBER"]
                if not _serves(row):
                    offices.add(key)
    # An office without members that several credit unions list belongs to a vendor.
    for key in offices:
        if len(owners[key]) > 1:
            del left[key]
    out: dict[str, Counter[str]] = defaultdict(Counter)
    seen: set[tuple[tuple[str, str], str]] = set()
    for row in new.rows(_BRANCHES, _ADDRESS_COLUMNS):
        key = _address_key(row)
        if key in left and (place := (key, row["JOIN_NUMBER"])) not in had | seen:
            seen.add(place)
            out[left[key]][row["JOIN_NUMBER"]] += 1
    return out


def _county_name(row: Row) -> str:
    # The name of this column has changed over the years.
    return row.get("PHYSICALADDRESSCOUNTYNAME2") or row.get("PHYSICALADDRESSCOUNTYNAME") or ""


def _location(row: Row, atm: bool) -> dict[str, JsonValue]:
    def address(kind: str) -> dict[str, JsonValue]:
        names = {"LINE1": "street", "LINE2": "street_2", "CITY": "city", "STATECODE": "state"}
        names |= {"POSTALCODE": "zip"}
        return {name: _text(row.get(f"{kind}ADDRESS{part}")) for part, name in names.items()}

    here, mail = address("PHYSICAL"), address("MAILING")
    out: dict[str, JsonValue] = {
        "charter_number": _number(row["CU_NUMBER"]),
        "credit_union": _text(row["CU_NAME"]),
        "site_id": _number(row.get("SITEID")),
        "name": _text(row["SITENAME"]),
        "type": _text(row["SITETYPENAME"]),
        **here,
        "county": _text(_county_name(row)),
        "country": _text(row.get("PHYSICALADDRESSCOUNTRY")),
    }
    if atm:
        return out
    return out | {
        "main_office": {"Yes": True, "No": False}.get(row["MAINOFFICE"]),
        "phone": _phone(row.get("PHONENUMBER")),
        "hours": _text(row.get("HOURSOFOPERATION")),
        "member_services": _flag(row.get("MEMBERSERVICES")),
        "atm": _flag(row.get("ATM")),
        "drive_through": _flag(row.get("DRIVETHRU")),
        "in_shared_branch_network": _flag(row.get("SHRD_SERV_CNTR_NET")),
        "mailing_address": mail if any(mail.values()) and mail != here else None,
    }


class CreditUnionAdapter(SourceAdapter):
    provider_id = "ncua-credit-unions"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings, self._http = settings, http
        self._files, self._tables = Memory(), Memory()
        self._held: dict[str, list[str]] = {"files": [], "tables": []}
        self._few = asyncio.Semaphore(3)
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {
            "institutions.search",
            "institutions.get",
            "branches.search",
            "institutions.changes",
        }

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NCUA Credit Unions",
            description=(
                "Find US credit unions by size, place, growth and services, and read who runs "
                "them, their branches and their quarterly call reports."
            ),
            homepage=_HOMEPAGE,
            license="U.S. Government work. Each credit union reports its own facts.",
            attribution="National Credit Union Administration (NCUA)",
            capabilities=(
                CapabilityDescriptor(
                    id="institutions.search",
                    summary=(
                        "Which credit unions fit a state, city, asset size, member count or staff "
                        "size, which are growing or shrinking, which have no mobile app, and which "
                        "list a site of a core system vendor?"
                    ),
                    input_model=InstitutionSearch,
                ),
                CapabilityDescriptor(
                    id="institutions.get",
                    summary=(
                        "How large is this credit union, who is its chief executive, what does it "
                        "lend, earn and spend, and how has it grown over several quarters?"
                    ),
                    input_model=InstitutionGet,
                ),
                CapabilityDescriptor(
                    id="branches.search",
                    summary=(
                        "Where are this credit union's branches, ATMs and head office, and which "
                        "credit unions have a branch in this city or county?"
                    ),
                    input_model=BranchSearch,
                ),
                CapabilityDescriptor(
                    id="institutions.changes",
                    summary=(
                        "Which credit unions merged, closed, were chartered, were renamed or "
                        "replaced their chief executive between two quarters?"
                    ),
                    input_model=ChangeSearch,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        try:
            if capability_id == "institutions.search":
                return await self._search(cast(InstitutionSearch, options))
            if capability_id == "institutions.get":
                return await self._get(cast(InstitutionGet, options))
            if capability_id == "branches.search":
                return await self._branches(cast(BranchSearch, options))
            if capability_id == "institutions.changes":
                return await self._changes(cast(ChangeSearch, options))
        except (zipfile.BadZipFile, zlib.error) as error:
            self._files, self._tables = Memory(), Memory()
            raise UpstreamError("The NCUA sent a damaged file. Try again") from error
        finally:
            free_memory()
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    def _room(self, kind: Literal["files", "tables"], key: str, limit: int) -> Memory:
        """The kept files or tables. All are dropped when there are too many."""
        held = self._held[kind]
        if key not in held:
            if len(held) >= limit:
                held.clear()
                setattr(self, f"_{kind}", Memory())
            held.append(key)
        return self._files if kind == "files" else self._tables

    async def _archive(self, quarter: str) -> _Archive:
        async def build() -> _Archive:
            async with self._few:
                file = await read_file(
                    self._http,
                    self._settings,
                    provider=self.provider_id,
                    url=f"{_FILES}{quarter}.zip",
                    allowed_hosts=(HOST,),
                    max_bytes=_MAX_FILE_BYTES,
                    whole=True,
                )
            return _Archive(quarter, file)

        return await self._room("files", quarter, _KEPT_FILES).remember(quarter, build)

    async def _table(self, quarter: str) -> Table:
        """The headline columns of one quarter."""

        async def build() -> Table:
            archive = await self._archive(quarter)
            try:
                return await asyncio.to_thread(archive.table, _TREND)
            except (zipfile.BadZipFile, zlib.error) as error:
                self._files = Memory()
                raise UpstreamError(f"The NCUA sent a damaged file for {quarter}") from error

        return await self._room("tables", quarter, _KEPT_TABLES).remember(quarter, build)

    async def _newest(self) -> str:
        """The newest quarter that the NCUA has posted. It posts about ten weeks after its end."""

        async def build() -> str:
            today = _today()
            quarter = _back(f"{today.year}-{(today.month + 2) // 3 * 3:02d}", 1)
            for candidate in (_back(quarter, n) for n in range(4)):
                try:
                    await self._archive(candidate)
                except UpstreamError as error:
                    if error.upstream_status != 404:
                        raise
                else:
                    return candidate
            raise UpstreamError("The NCUA has posted no call report file for the last year")

        return await self._room("tables", "newest", _KEPT_TABLES).remember("newest", build)

    async def _latest(self) -> _Latest:
        quarter = await self._newest()

        async def build() -> _Latest:
            archive = await self._archive(quarter)
            table = await asyncio.to_thread(archive.table, _LATEST)
            trade_names = await asyncio.to_thread(archive.trade_names)
            sites = await asyncio.to_thread(archive.vendor_sites)
            return _Latest(archive, table, trade_names, sites)

        return await self._room("tables", "latest", _KEPT_TABLES).remember("latest", build)

    async def _posted(self, quarter: str) -> Table:
        try:
            return await self._table(quarter)
        except UpstreamError as error:
            if error.upstream_status != 404:
                raise
            newest = await self._newest()
            raise InvalidOptions(
                f"The NCUA has not posted a file for {quarter}. The newest is {newest}"
            ) from error

    def _organization(self, facts: dict[str, JsonValue], url: str) -> Organization:
        place = ", ".join(str(facts[key]) for key in ("city", "state") if facts.get(key))
        name, charter = str(facts["name"]), str(facts["charter_number"])
        numbers = {"ncua_charter": charter, "rssd_id": facts.get("rssd_id")}
        return Organization(
            id=f"{self.provider_id}:{charter}",
            provider=self.provider_id,
            title=name,
            name=name,
            legal_name=name,
            headquarters=place or None,
            location=place or None,
            website=cast("str | None", facts.get("website")),
            industry="Credit union",
            url=url,
            identifiers={key: str(value) for key, value in numbers.items() if value},
            attributes=facts,
        )

    def _result(
        self,
        urls: Sequence[str],
        data: dict[str, JsonValue],
        primitives: Sequence[Primitive],
        page: Page | None = None,
    ) -> AdapterResult:
        return AdapterResult(
            data=data,
            source_urls=list(urls),
            upstream_status=200,
            page=page,
            primitives=list(primitives),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    async def _search(self, options: InstitutionSearch) -> AdapterResult:
        latest = await self._latest()
        quarter, note = latest.archive.quarter, _NOTE
        year_ago = _back(quarter, 4)
        urls = [latest.archive.url]
        try:
            before = await self._table(year_ago)
            urls.append(f"{_FILES}{year_ago}.zip")
        except UpstreamError as error:
            if "growth" in " ".join((*options.model_fields_set, options.sort_by)):
                raise
            note_unread()
            before = {}
            note += f" The file of a year before could not be read, so growth is missing. {error}."

        def pick() -> tuple[list[str], dict[str, JsonValue]]:
            kept, passed = list(latest.table), {}
            for test in _tests(options, latest, before):
                kept = [join for join in kept if test.fits(join, latest.table[join])]
                passed[test.label] = len(kept)
            return kept, cast(dict[str, JsonValue], passed)

        found, passed = await asyncio.to_thread(pick)

        def facts(join: str) -> dict[str, JsonValue]:
            row = latest.table[join]
            return _figures(row) | _against(row, before.get(join))

        def value(join: str) -> float | None:
            if options.sort_by == "employees":
                return _staff(latest.table[join])
            return cast("float | None", facts(join)[_SORT_FIELDS[options.sort_by]])

        values = {join: value(join) for join in found}
        sign = 1 if options.sort_order == "asc" else -1
        # The names that fit best come first, unless an order was asked for.
        best = set(latest.named(options.name)[0]) if options.name else set()
        if "sort_by" in options.model_fields_set:
            best.clear()
        found.sort(
            key=lambda join: (
                join not in best,
                values[join] is None,
                sign * (values[join] or 0),
                latest.table[join]["CU_NAME"],
            )
        )
        shown = found[options.offset : options.offset + options.limit]
        rows = [
            _identity(join, latest.table[join], latest.trade_names.get(join, []))
            | facts(join)
            | _vendors(latest.table[join], latest.vendor_sites.get(join, []))
            for join in shown
        ]
        if options.vendor:
            note += f" {_CORE_NOTE}"
        if "growth" in options.sort_by or any("growth" in label for label in passed):
            note += (
                " Growth can come from a merger. equity_gained_from_mergers_usd shows when a "
                "credit union took over another one in the year."
            )
        if not found:
            label = next(name for name, left in passed.items() if not left)
            note = (
                f"No credit union passes the {label} filter together with those before it. {note}"
            )
            note = note + latest.close(options.name) if options.name else note
        elif not shown:
            note = f"Only {len(found):,} credit unions fit, fewer than the offset. {note}"
        return self._result(
            urls,
            {
                "institutions": cast(JsonValue, rows),
                "count": len(rows),
                "total": len(found),
                "left_after_each_filter": passed,
                "report_date": _report_day(quarter),
                "growth_since": _report_day(year_ago),
                "file_posted": latest.archive.posted,
                "note": f"{note} {_PEOPLE_NOTE}",
            },
            [self._organization(row, latest.archive.url) for row in rows],
            _page(options.offset, options.limit, len(found)),
        )

    async def _find(self, options: InstitutionGet, latest: _Latest) -> str:
        """The one credit union that is meant, or an error that says what to change."""
        table = latest.table
        if options.charter_number is not None:
            charter = str(options.charter_number)
            for join, row in table.items():
                if row["CU_NUMBER"] == charter:
                    return join
            return await self._gone(charter, latest)
        if options.website:
            domain = _domain(options.website)
            found = [join for join, row in table.items() if _has_site(row, domain)]
            missing = f"No credit union reports the website {domain}. Try its name"
        else:
            typed = cast(str, options.name)
            found = latest.named(typed, options.state)[0]
            missing = f"No credit union fits the name {typed}.{latest.close(typed)}"
            missing += " A merged or closed one is in institutions.changes"
        if not found:
            raise ResourceNotFound(missing)
        if len(found) == 1:
            return found[0]
        found.sort(key=lambda join: _size_order(table[join]))
        names = ", ".join(
            f"{r['CU_NAME']} ({r['CITY']} {r['STATE']}, charter {r['CU_NUMBER']})"
            for r in (table[join] for join in found[:8])
        )
        raise InvalidOptions(
            f"{len(found)} credit unions fit. Set charter_number. They are {names}"
        )

    async def _gone(self, charter: str, latest: _Latest) -> str:
        """Follow a charter number that was in use a year ago."""
        year_ago = _back(latest.archive.quarter, 4)
        for join, row in (await self._table(year_ago)).items():
            if row["CU_NUMBER"] == charter:
                if join in latest.table:
                    return join
                raise ResourceNotFound(
                    f"Charter {charter}, {row['CU_NAME']} in {row['STATE']}, was in the file for "
                    f"{year_ago} and is no longer there. It may have merged or closed. See "
                    "institutions.changes"
                )
        raise ResourceNotFound(
            f"No credit union has charter {charter} now or a year ago. Find the number with "
            "institutions.search"
        )

    async def _get(self, options: InstitutionGet) -> AdapterResult:
        latest = await self._latest()
        join = await self._find(options, latest)
        row = latest.table[join]
        archive, newest = latest.archive, latest.archive.quarter
        full = await asyncio.to_thread(archive.everything, join, row["CU_NUMBER"])
        step = 4 if options.trend_step == "year" else 1
        quarters = [_back(newest, step * n) for n in range(options.trend_points)]
        wanted = [quarter for quarter in quarters if quarter >= _FIRST_QUARTER]
        year_ago = _back(newest, 4)
        tables = await asyncio.gather(
            *(self._table(quarter) for quarter in {*wanted[1:], year_ago}), return_exceptions=True
        )
        read: dict[str, Table] = {newest: latest.table}
        failed: list[str] = []
        for quarter, table in zip({*wanted[1:], year_ago}, tables, strict=True):
            if isinstance(table, UpstreamError):
                failed.append(quarter)
            elif isinstance(table, BaseException):
                raise table
            else:
                read[quarter] = table
        trend: list[JsonValue] = [
            {"report_date": _report_day(quarter), "name": _text(past["CU_NAME"]), **_figures(past)}
            for quarter in wanted
            if quarter in read and (past := read[quarter].get(join))
        ]
        facts = _identity(join, row, latest.trade_names.get(join, []))
        note = f"{_NOTE} {_CORE_NOTE}"
        if options.charter_number not in (None, facts["charter_number"]):
            note += f" It had charter {options.charter_number} until a year ago or less."
        if len(wanted) < len(quarters):
            note += f" The files read here start with {_FIRST_QUARTER}, so the trend is shorter."
        if failed:
            note_unread(errors=[table for table in tables if isinstance(table, UpstreamError)])
            note += f" These files could not be read: {', '.join(sorted(failed))}."
        if len(trend) < len(wanted) - len(set(failed) & set(wanted)):
            note += " It is not in every file of the trend, so it filed no report there."
        if facts["contact_note"]:
            note += " No paid staff can mean that a sponsor pays them or that volunteers run it."
        data: dict[str, JsonValue] = {
            "institution": facts | _profile(full, latest.vendor_sites.get(join, [])),
            "change_from_a_year_ago": _against(row, read.get(year_ago, {}).get(join)),
            "trend": trend,
            "report_date": _report_day(newest),
            "file_posted": archive.posted,
            "membership_type_note": (
                "The NCUA file gives membership_type_code without its meaning. State charters "
                "have 99."
            ),
            "people_note": _PEOPLE_NOTE,
            "note": note,
        }
        if options.include_all_accounts:
            data["all_accounts"] = await asyncio.to_thread(_all_accounts, archive, full)
        used = [archive.url, *(f"{_FILES}{q}.zip" for q in sorted(read, reverse=True)[1:])]
        people = [
            Person(
                id=f"{self.provider_id}:{facts['charter_number']}:{column.casefold()}",
                provider=self.provider_id,
                title=f"{name}, {role} of {facts['name']}",
                name=name,
                roles=[role],
                affiliations=[str(facts["name"])],
                url=archive.url,
                attributes={"note": _PEOPLE_NOTE},
            )
            for role, column in list(_PEOPLE.items())[:2]
            if (name := _person(full, column))
        ]
        return self._result(used, data, [self._organization(facts, archive.url), *people])

    async def _branches(self, options: BranchSearch) -> AdapterResult:
        latest = await self._latest()
        table, atm = latest.table, options.place_type == "atm"
        joins: set[str] | None = None
        if options.charter_number is not None:
            charter = str(options.charter_number)
            joins = {join for join, row in table.items() if row["CU_NUMBER"] == charter}
            if not joins:
                joins = {await self._gone(charter, latest)}
        fitting = 0
        if options.credit_union:
            best, every = latest.named(options.credit_union)
            if not best:
                raise ResourceNotFound(
                    f"No credit union fits the name {options.credit_union}."
                    f"{latest.close(options.credit_union)}"
                )
            if joins is None:
                joins, fitting = set(best), len(best)
            elif joins.isdisjoint(every):
                charter_name = table[min(joins)]["CU_NAME"]
                raise InvalidOptions(
                    f"charter_number and credit_union name two different credit unions. Charter "
                    f"{options.charter_number} is {charter_name}. Leave one of them out"
                )
        city, county = _joined(options.city or ""), _county(options.county or "")
        tests: dict[str, Callable[[Row], bool]] = {}
        if joins is not None:
            tests["credit_union"] = lambda row: row["JOIN_NUMBER"] in joins
        if options.state:
            tests["state"] = lambda row: row["PHYSICALADDRESSSTATECODE"] == options.state
        if city:
            tests["city"] = lambda row: _joined(row["PHYSICALADDRESSCITY"]) == city
        if county:
            tests["county"] = lambda row: _county(_county_name(row)) == county
        if options.zip:
            digits = options.zip[:5]
            tests["zip"] = lambda row: row["PHYSICALADDRESSPOSTALCODE"].startswith(digits)
        if not atm:
            tests["place_type"] = lambda row: _serves(row) == (options.place_type == "branch")

        def pick() -> tuple[list[Row], dict[str, int]]:
            kept, passed = [], dict.fromkeys(tests, 0)
            for row in latest.archive.rows(_ATMS if atm else _BRANCHES):
                for label, fits in tests.items():
                    if not fits(row):
                        break
                    passed[label] += 1
                else:
                    kept.append(row)
            return kept, passed

        rows, passed = await asyncio.to_thread(pick)
        rows.sort(
            key=lambda row: (
                _size_order(table.get(row["JOIN_NUMBER"], {"CU_NAME": row["CU_NAME"]})),
                row.get("MAINOFFICE") != "Yes",
                row["PHYSICALADDRESSSTATECODE"],
                row["PHYSICALADDRESSCITY"],
                row["SITENAME"],
            )
        )
        shown = [_location(r, atm) for r in rows[options.offset : options.offset + options.limit]]
        largest = Counter((row["CU_NAME"], row["CU_NUMBER"]) for row in rows).most_common(10)
        kind = {"branch": "branch", "atm": "ATM", "other_site": "site without member service"}[
            options.place_type
        ]
        note = (
            f"Each credit union reports its own places, and the list can differ from its {kind} "
            "count. Shared branches and network ATMs of other owners are not listed."
        )
        if atm:
            note += " Many credit unions report no ATMs of their own."
        elif options.place_type == "other_site":
            note = (
                "The credit union says that members are not served at these places. They can be "
                "head offices, backup sites, record stores or offices of a vendor."
            )
        elif hidden := list(passed.values())[-2] - len(rows):
            note += (
                f" Places left out because they serve no members: {hidden:,}. They can be head "
                "offices, backup sites or vendor offices. Set place_type to other_site to see them."
            )
        if fitting > 1:
            note += f" The name fits {fitting} credit unions. Set charter_number to keep one."
        if not rows:
            label = next(name for name, left in passed.items() if not left)
            note = (
                f"No credit union reports a {kind} that passes the {label} filter together with "
                f"those before it. {note}"
            )
        elif not shown:
            note = f"Only {len(rows):,} places fit, fewer than the offset. {note}"
        url = latest.archive.url
        return self._result(
            [url],
            {
                "branches": cast(JsonValue, shown),
                "count": len(shown),
                "total": len(rows),
                "left_after_each_filter": cast(JsonValue, passed),
                "most_places_by_credit_union": [
                    {"credit_union": name, "charter_number": int(charter), "places": places}
                    for (name, charter), places in largest
                ],
                "report_date": _report_day(latest.archive.quarter),
                "file_posted": latest.archive.posted,
                "note": note,
            },
            [
                Place(
                    id=(
                        f"{self.provider_id}:{place['charter_number']}:{options.place_type}:"
                        f"{place['site_id']}"
                    ),
                    provider=self.provider_id,
                    title=f"{place['credit_union']}, {place['name']}",
                    name=str(place["name"]),
                    address=", ".join(
                        str(place[key]) for key in ("street", "city", "state", "zip") if place[key]
                    ),
                    place_type=kind,
                    url=url,
                    identifiers={"ncua_charter": str(place["charter_number"])},
                    attributes=place,
                )
                for place in shown
            ],
            _page(options.offset, options.limit, len(rows)),
        )

    async def _changes(self, options: ChangeSearch) -> AdapterResult:
        to_quarter = options.to_quarter or await self._newest()
        from_quarter = options.from_quarter or _back(to_quarter, 4)
        if from_quarter >= to_quarter:
            raise InvalidOptions(f"The newest file is {to_quarter}. Use an earlier from_quarter")
        if from_quarter < _FIRST_QUARTER:
            raise InvalidOptions(f"Set from_quarter. The files start with {_FIRST_QUARTER}")
        after = await self._posted(to_quarter)
        before = await self._posted(from_quarter)
        old, new = await self._archive(from_quarter), await self._archive(to_quarter)
        gone = options.change == "merged_or_closed"
        table = before if gone else after

        def fits(join: str, wanted: Sequence[str]) -> bool:
            row = table[join]
            names = [_core(rows[join]["CU_NAME"]) for rows in (before, after) if join in rows]
            return (
                options.state in (None, row["STATE"])
                and _assets(row) >= (options.min_assets_usd or 0)
                and (not wanted or any(_fits(wanted, name, _where(row)) for name in names))
            )

        everything = _changed(options.change, before, after)
        found: list[str] = []
        for wanted in _readings(options.name or ""):
            found = found or [join for join in everything if fits(join, wanted)]
        shown = found[options.offset : options.offset + options.limit]
        moved = await asyncio.to_thread(_moved_in, old, new, set(shown)) if gone and shown else {}

        def facts(join: str) -> dict[str, JsonValue]:
            row, past = table[join], before.get(join, {})
            out: dict[str, JsonValue] = {
                "change": options.change,
                "charter_number": _number(row["CU_NUMBER"]),
                "name": _text(row["CU_NAME"]),
                "city": _text(row["CITY"]),
                "state": _text(row["STATE"]),
                "charter_type": _CHARTERS.get(row["CU_TYPE"]),
                "chief_executive": _person(row, "CEO"),
                "figures_from": _report_day(from_quarter if gone else to_quarter),
                **_figures(row),
            }
            if gone:
                out["now_at_its_address"] = [
                    {
                        "charter_number": _number(after[other]["CU_NUMBER"]),
                        "name": _text(after[other]["CU_NAME"]),
                        "state": _text(after[other]["STATE"]),
                        "branches_at_old_addresses": places,
                        "equity_gained_from_mergers_usd": _against(after[other], before.get(other))[
                            "equity_gained_from_mergers_usd"
                        ],
                    }
                    for other, places in moved.get(join, Counter()).most_common(5)
                    if other in after
                ]
            elif options.change == "renamed":
                out["former_name"] = _text(past["CU_NAME"])
            elif options.change == "charter_changed":
                out["former_charter_number"] = _number(past["CU_NUMBER"])
                out["former_charter_type"] = _CHARTERS.get(past["CU_TYPE"])
            elif options.change == "new_chief_executive":
                first = [_joined(r.get("CEO_F") or "") for r in (past, row)]
                out["former_chief_executive"] = _person(past, "CEO")
                out["may_be_the_same_person"] = first[0] == first[1]
            return out

        rows = [facts(join) for join in shown]
        note = {
            "merged_or_closed": (
                "These filed a report for the first quarter and not for the second. The file does "
                "not say why or who took them over. now_at_its_address lists credit unions that "
                "have a new branch at an old address, which often means a merger. A gain in "
                "equity from mergers supports it."
            ),
            "new": "These filed for the second quarter and not for the first.",
            "renamed": (
                "The same credit union under another name. After a merger the larger name can move "
                "to the charter that stays."
            ),
            "new_chief_executive": (
                "The reported manager or chief executive has another last name. The date of the "
                "change is not in the file. A marriage can also change a name."
            ),
            "charter_changed": "Most of these moved between a federal and a state charter.",
        }[options.change]
        if not found:
            note = (
                f"No such change between {from_quarter} and {to_quarter} fits the filters. "
                f"{len(everything):,} fit without them. {note}"
            )
        elif not shown:
            note = f"Only {len(found):,} fit, fewer than the offset. {note}"
        return self._result(
            [new.url, old.url],
            {
                "changes": cast(JsonValue, rows),
                "count": len(rows),
                "total": len(found),
                "from_report_date": _report_day(from_quarter),
                "to_report_date": _report_day(to_quarter),
                "credit_unions_before": len(before),
                "credit_unions_after": len(after),
                "file_posted": new.posted,
                "note": f"{note} {_NOTE} {_PEOPLE_NOTE}",
            },
            [
                Event(
                    id=f"{self.provider_id}:{options.change}:{to_quarter}:{row['charter_number']}",
                    provider=self.provider_id,
                    title=f"{row['name']}: {options.change.replace('_', ' ')}",
                    name=str(row["name"]),
                    start_at=datetime.combine(
                        date.fromisoformat(_report_day(from_quarter)), datetime.min.time(), UTC
                    ),
                    end_at=datetime.combine(
                        date.fromisoformat(_report_day(to_quarter)), datetime.min.time(), UTC
                    ),
                    location=f"{row['city']}, {row['state']}",
                    url=new.url,
                    identifiers={"ncua_charter": str(row["charter_number"])},
                    attributes=row,
                )
                for row in rows
            ],
            _page(options.offset, options.limit, len(found)),
        )


def _page(offset: int, limit: int, total: int) -> Page:
    after = offset + limit
    return Page(next_cursor=str(after) if after < total else None, total=total)


def _all_accounts(archive: _Archive, row: Row) -> list[JsonValue]:
    """Every account that the credit union filled in, with the name the NCUA gives it."""
    out: list[JsonValue] = []
    for account in archive.rows("ACCTDESC.TXT"):
        code = account["ACCOUNT"].strip().upper()
        value = _text(row.get(code))
        if value and code.startswith("ACCT_"):
            number = _number(value)
            out.append(
                {
                    "code": code.removeprefix("ACCT_"),
                    "account": _text(account["ACCTNAME"]),
                    "value": value if number is None else number,
                }
            )
    return out


def build_adapters(settings: Settings, http: HttpGateway) -> tuple[SourceAdapter, ...]:
    return (CreditUnionAdapter(settings, http),)
