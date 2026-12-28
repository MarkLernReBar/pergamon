"""Who owns, runs and buys US health care facilities, from Medicare enrollment records.

The Centers for Medicare & Medicaid Services (CMS) publishes three kinds of table for hospitals,
nursing homes, hospices, home health agencies, rural health clinics and community health centers:
enrollments, owners and changes of ownership. Facilities report the facts themselves on form
CMS-855A. The tables hold current Medicare enrollments only.

Some facts are only in files that CMS lists beside a table: extra NPIs, extra addresses, the
services that outside parties provide to nursing homes, and the changes of ownership of hospices,
home health agencies, rural health clinics and community health centers.

The CMS data service ignores a filter it does not understand and returns every row instead of an
error. Each read here checks the rows it gets back against the filter it sent.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from itertools import pairwise
from typing import Annotated, Literal, cast
from urllib.parse import urlencode

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.company_names import SAME_WORD
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Event, Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, read_file
from pergamon.providers.utils import as_list, as_object, if_read, optional_int

HOST = "data.cms.gov"
ALLOWED_HOSTS = (HOST,)
_API = f"https://{HOST}/data-api/v1"
_PAGES = f"https://{HOST}/provider-characteristics/hospitals-and-other-facilities"
_CACHE_SECONDS = 86_400
_TIMEOUT_SECONDS = 60.0
# The service silently shortens replies above this size.
_PAGE_ROWS = 5_000
_ROW_BYTES = 2_500
_MAX_OWNER_ROWS = 30_000
_MAX_FACILITIES = 375
# More IDs than this make an address the service refuses.
_IDS_PER_REQUEST = 75
# Each condition adds about 230 characters to an address that may hold about 8,000.
_MAX_NAME_CONDITIONS = 22
_MAX_FILE_BYTES = 100_000_000

FacilityType = Literal[
    "hospital",
    "nursing_home",
    "hospice",
    "home_health_agency",
    "rural_health_clinic",
    "community_health_center",
]
Role = Literal[
    "owner",
    "trustee",
    "managing_control",
    "officer",
    "director",
    "managing_employee",
    "lender",
    "additional_disclosable_party",
    "other",
]
ChangeType = Literal["change_of_ownership", "acquisition_merger", "consolidation"]
Service = Literal[
    "operational_control",
    "managerial_control",
    "financial_control",
    "policies_and_procedures",
    "financial_services",
    "cash_management",
    "management_services",
    "administrative_services",
    "clinical_consulting",
    "accounting",
]


@dataclass(frozen=True, slots=True)
class _Table:
    """A CMS table. The ID is the one CMS keeps pointed at its newest release."""

    uuid: str
    slug: str

    @property
    def page(self) -> str:
        return f"{_PAGES}/{self.slug}"

    @property
    def rows(self) -> str:
        return f"{_API}/dataset/{self.uuid}/data"

    def record(self, **match: str) -> str:
        """A link that opens the published rows behind one record."""
        columns = {"enrollment": "ENROLLMENT ID", "owner": "ASSOCIATE ID - OWNER"}
        columns |= {"buyer": "ENROLLMENT ID - BUYER", "seller": "ENROLLMENT ID - SELLER"}
        return f"{self.rows}?{urlencode({f'filter[{columns[k]}]': v for k, v in match.items()})}"


_OWNERS: dict[FacilityType, _Table] = {
    "hospital": _Table("029c119f-f79c-49be-9100-344d31d10344", "hospital-all-owners"),
    "nursing_home": _Table(
        "afe44b85-cc6d-40d7-b5df-00ae8910d1d2", "skilled-nursing-facility-all-owners"
    ),
    "hospice": _Table("e983965e-1603-4cb8-82b5-c40090e380d1", "hospice-all-owners"),
    "home_health_agency": _Table(
        "fc009b2d-7846-44b1-b4a1-692f0c143879", "home-health-agency-all-owners"
    ),
    "rural_health_clinic": _Table(
        "ab03c9bc-0c22-4ca4-b032-21dd3408210d", "rural-health-clinic-all-owners"
    ),
    "community_health_center": _Table(
        "ed289c89-0bb8-4221-a20a-85776066381b", "federally-qualified-health-center-all-owners"
    ),
}
_ENROLLMENTS: dict[FacilityType, _Table] = {
    "hospital": _Table("f6f6505c-e8b0-4d57-b258-e2b94133aaf2", "hospital-enrollments"),
    "nursing_home": _Table(
        "5f2c306f-3b1c-42cd-b037-187b2ce22126", "skilled-nursing-facility-enrollments"
    ),
    "hospice": _Table("25704213-e833-4b8b-9dbc-58dd17149209", "hospice-enrollments"),
    "home_health_agency": _Table(
        "15f64ab4-3172-4a27-b589-ebd67a6d28aa", "home-health-agency-enrollments"
    ),
    "rural_health_clinic": _Table(
        "3b7e7659-067e-41ea-8e36-f9ee2036e1f6", "rural-health-clinic-enrollments"
    ),
    "community_health_center": _Table(
        "4bcae866-3411-439a-b762-90a6187c194b", "federally-qualified-health-center-enrollments"
    ),
}
_CHANGES: dict[FacilityType, _Table] = {
    "hospital": _Table("c04031db-54ce-461c-85d1-d2613d71f167", "hospital-change-of-ownership"),
    "nursing_home": _Table(
        "f557a6ed-95b3-4a22-8433-4175db2dec1c", "skilled-nursing-facility-change-of-ownership"
    ),
}
# The changes of the other kinds are only in a ZIP file listed beside their enrollments.
_CHANGE_OWNERS: dict[FacilityType, _Table] = {
    "hospital": _Table(
        "60625dc8-b621-45f0-9423-077fd133b13e", "hospital-change-of-ownership-owner-information"
    ),
    "nursing_home": _Table(
        "a4358712-e910-4eaf-8f24-5e90ba3cf8d0",
        "skilled-nursing-facility-change-of-ownership-owner-information",
    ),
}
_FILE_PREFIX: dict[FacilityType, str] = {
    "hospital": "Hospital",
    "nursing_home": "SNF",
    "hospice": "Hospice",
    "home_health_agency": "HHA",
    "rural_health_clinic": "RHC",
    "community_health_center": "FQHC",
}

# Published role codes in each plain group. Codes 63, 71, 72, 85 and 86 are for nursing homes.
_ROLE_CODES: dict[Role, tuple[str, ...]] = {
    "owner": ("01", "03", "34", "35", "38", "39", "85", "86"),
    "trustee": ("71",),
    "managing_control": ("43",),
    "officer": ("40",),
    "director": ("41", "63"),
    "managing_employee": ("25", "42"),
    "lender": ("36", "37"),
    "additional_disclosable_party": ("72",),
    "other": ("44",),
}
_ROLE_OF = {code: role for role, codes in _ROLE_CODES.items() for code in codes}
_ROLE_RANK = {role: rank for rank, role in enumerate(_ROLE_CODES)}
_DIRECT = ("34", "85")
# Published codes. CMS calls 01, 02 and 03 a type of control and the rest a type of service.
_SERVICE_CODES: dict[str, Service] = {
    "01": "operational_control",
    "02": "managerial_control",
    "03": "financial_control",
    "04": "policies_and_procedures",
    "05": "financial_services",
    "06": "cash_management",
    "07": "management_services",
    "08": "administrative_services",
    "09": "clinical_consulting",
    "10": "accounting",
}
_CHANGE_TYPES: dict[str, ChangeType] = {
    "CH": "change_of_ownership",
    "AM": "acquisition_merger",
    "CO": "consolidation",
}
_ORG_TYPES = {
    "CORPORATION - OWNER": "corporation",
    "LLC - OWNER": "LLC",
    "MEDICAL PROVIDER SUPPLIER - OWNER": "medical provider or supplier",
    "MANAGEMENT SERVICES COMPANY - OWNER": "management services company",
    "MEDICAL STAFFING COMPANY - OWNER": "medical staffing company",
    "HOLDING COMPANY - OWNER": "holding company",
    "INVESTMENT FIRM - OWNER": "investment firm",
    "FINANCIAL INSTITUTION - OWNER": "bank or financial institution",
    "CONSULTING FIRM - OWNER": "consulting firm",
    "FOR PROFIT - OWNER": "for profit",
    "NON PROFIT - OWNER": "nonprofit",
    "PRIVATE EQUITY COMPANY - OWNER": "private equity company",
    "REIT - OWNER": "real estate investment trust",
    "CHAIN HOME OFFICE - OWNER": "chain home office",
}
# Only the nursing home table has these.
_NURSING_ORG_TYPES = {
    "TRUST OR TRUSTEE - OWNER": "trust or trustee",
    "PARENT COMPANY - OWNER": "parent company",
}
_ORG_NAMES = ("ORGANIZATION NAME - OWNER", "DOING BUSINESS AS NAME - OWNER")
_PERSON_NAMES = ("FIRST NAME - OWNER", "MIDDLE NAME - OWNER", "LAST NAME - OWNER")
_SPACED_NAMES = (*_ORG_NAMES, "LAST NAME - OWNER")
_OWNER_COLUMNS = (
    "ENROLLMENT ID",
    "ASSOCIATE ID",
    "ORGANIZATION NAME",
    "ASSOCIATE ID - OWNER",
    "TYPE - OWNER",
    "ROLE CODE - OWNER",
    "ROLE TEXT - OWNER",
    "ASSOCIATION DATE - OWNER",
    *_PERSON_NAMES,
    "TITLE - OWNER",
    *_ORG_NAMES,
    "ADDRESS LINE 1 - OWNER",
    "ADDRESS LINE 2 - OWNER",
    "CITY - OWNER",
    "STATE - OWNER",
    "ZIP CODE - OWNER",
    "PERCENTAGE OWNERSHIP",
    "CREATED FOR ACQUISITION - OWNER",
    *_ORG_TYPES,
    "OTHER TYPE TEXT - OWNER",
    "OWNED BY ANOTHER ORG OR IND - OWNER",
)
# The owners of buyers and sellers come without these.
_CHANGE_OWNERS_LACK = {
    "PRIVATE EQUITY COMPANY - OWNER": "private_equity",
    "REIT - OWNER": "reit",
    "CHAIN HOME OFFICE - OWNER": None,
    "OWNED BY ANOTHER ORG OR IND - OWNER": "owned_by_others",
    "PARENT COMPANY - OWNER": "parent_company",
}
_CHANGE_OWNER_COLUMNS = tuple(c for c in _OWNER_COLUMNS if c not in _CHANGE_OWNERS_LACK)
_PARTY_COLUMNS = (
    "ENROLLMENT ID",
    "ASSOCIATE ID - OWNER",
    "ORGANIZATION NAME - OWNER",
    "FIRST NAME - OWNER",
    "LAST NAME - OWNER",
    "EFCTV DT",
)
_SERVICE_COLUMNS = (*_PARTY_COLUMNS, "ADDP SRVCS TYPE CD", "ADDP SRVCS TYPE DESC")
_PARTY_ROLE_COLUMNS = (
    *_PARTY_COLUMNS,
    "SUB ROLE CD",
    "SUB ROLE DESC",
    "ADDP PECOS ASCT CNTL ID",
    "ADDP SUB FIRST NAME",
    "ADDP SUB LAST NAME",
    "ADDP SUB ORG NAME",
)
_NPI_COLUMNS = ("ENROLLMENT ID", "NPI")
_PLACE_COLUMNS = (
    "ENROLLMENT ID",
    "ADDRESS LINE 1",
    "ADDRESS LINE 2",
    "CITY",
    "STATE",
    "ZIP CODE",
)
_ENROLLMENT_COLUMNS = (
    "ENROLLMENT ID",
    "ENROLLMENT STATE",
    "PROVIDER TYPE TEXT",
    "NPI",
    "MULTIPLE NPI FLAG",
    "CCN",
    "ASSOCIATE ID",
    "ORGANIZATION NAME",
    "DOING BUSINESS AS NAME",
    "INCORPORATION DATE",
    "INCORPORATION STATE",
    "ORGANIZATION TYPE STRUCTURE",
    "ORGANIZATION OTHER TYPE TEXT",
    "ADDRESS LINE 1",
    "ADDRESS LINE 2",
    "CITY",
    "STATE",
    "ZIP CODE",
)
_SIDES = ("BUYER", "SELLER")
_CHANGE_COLUMNS = (
    *(
        f"{column} - {side}"
        for side in _SIDES
        for column in (
            "ENROLLMENT ID",
            "ENROLLMENT STATE",
            "PROVIDER TYPE TEXT",
            "NPI",
            "MULTIPLE NPI FLAG",
            "CCN",
            "ASSOCIATE ID",
            "ORGANIZATION NAME",
            "DOING BUSINESS AS NAME",
        )
    ),
    "CHOW TYPE CODE",
    "CHOW TYPE TEXT",
    "EFFECTIVE DATE",
)

_STATE = Field(
    default=None,
    pattern=r"^[A-Za-z]{2}$",
    description="Two-letter state where the facility is, such as TX.",
)
_FACILITY_TYPE_HELP = (
    "Kind of facility. nursing_home means a skilled nursing facility. community_health_center "
    "means a federally qualified health center."
)


class OwnerSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    facility_type: FacilityType = Field(description=_FACILITY_TYPE_HELP)
    facility: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the facility's legal or trade name, in any order. A city can be added, such "
            "as memorial hospital gulfport."
        ),
    )
    owner: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the name of an owner, manager, officer or director. This can be a company "
            "such as Ensign Group or a person such as Jane Smith. Leave out middle names. Write a "
            "double first name with its space, such as Mary Ann."
        ),
    )
    owner_type: Literal["organization", "person"] | None = Field(
        default=None, description="Only companies and other organizations, or only people."
    )
    role: Role | Annotated[list[Role], Field(min_length=1, max_length=9)] | None = Field(
        default=None,
        description=(
            "One role or a list. owner covers direct, indirect and partnership stakes. lender "
            "covers mortgage and security interests. director includes governing body members. "
            "additional_disclosable_party covers nursing home landlords, lenders and service "
            "firms that are not owners."
        ),
    )
    private_equity: bool | None = Field(
        default=None,
        description=(
            "Organizations marked as private equity companies, or with false as not. Add role "
            "owner to skip landlords and service firms."
        ),
    )
    reit: bool | None = Field(
        default=None,
        description="Organizations marked as real estate investment trusts (REITs), or not.",
    )
    holding_company: bool | None = Field(
        default=None,
        description="Organizations marked as holding companies, or with false as not.",
    )
    min_percent: float | None = Field(
        default=None,
        gt=0,
        le=100,
        description="Smallest reported ownership percent. Rows with no percent are left out.",
    )
    state: str | None = _STATE
    enrollment_id: str | None = Field(
        default=None,
        pattern=r"^[OoIi]\d{14}$",
        description="Medicare enrollment ID of one facility, from facilities.search.",
    )
    include_details: bool = Field(
        default=False,
        description=(
            "Add the services each party provides to a nursing home and its roles in other "
            "service parties. For nursing_home only."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")

    @model_validator(mode="after")
    def check_scope(self) -> OwnerSearch:
        if not (
            self.facility
            or self.owner
            or self.enrollment_id
            or True in (self.private_equity, self.reit, self.holding_company)
        ):
            raise ValueError(
                "Give a facility, an owner or an enrollment_id, or set private_equity, reit or "
                "holding_company to true"
            )
        if self.owner_type == "person" and self.flags():
            raise ValueError(
                "private_equity, reit and holding_company describe organizations. Leave them out "
                "for owner_type person"
            )
        if self.include_details and self.facility_type != "nursing_home":
            raise ValueError("include_details works with nursing_home only")
        return self

    def role_list(self) -> list[Role]:
        if self.role is None:
            return []
        return [self.role] if isinstance(self.role, str) else self.role

    def flags(self) -> dict[str, bool]:
        asked = {
            "PRIVATE EQUITY COMPANY - OWNER": self.private_equity,
            "REIT - OWNER": self.reit,
            "HOLDING COMPANY - OWNER": self.holding_company,
        }
        return {column: wanted for column, wanted in asked.items() if wanted is not None}


class OwnershipChangeSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    facility_type: FacilityType = Field(description=_FACILITY_TYPE_HELP)
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the name of the facility, the buyer or the seller, in any order.",
    )
    state: str | None = _STATE
    from_date: date | None = Field(
        default=None,
        description=(
            "Only changes that took effect on or after this date. The files start in January 2016."
        ),
    )
    to_date: date | None = Field(
        default=None, description="Only changes that took effect on or before this date."
    )
    change_type: ChangeType | None = Field(
        default=None,
        description=(
            "change_of_ownership means a new company bought or leased the facility. "
            "acquisition_merger means it joined another enrolled facility. consolidation means "
            "two became one new entity and is rare."
        ),
    )
    include_details: bool = Field(
        default=False,
        description=(
            "Add the owners, officers and managers of each buyer and seller, and their extra NPIs. "
            "One change can have 50 of them, so use a small limit."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return, newest first.")
    offset: int = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")

    @model_validator(mode="after")
    def check_dates(self) -> OwnershipChangeSearch:
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("from_date is after to_date")
        return self


class FacilitySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    facility_type: FacilityType = Field(description=_FACILITY_TYPE_HELP)
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the legal or trade name, in any order. A city can be added.",
    )
    chain: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the chain name that CMS gives a nursing home, such as Ensign Group. For "
            "nursing_home only."
        ),
    )
    state: str | None = _STATE
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="Full city name, such as St. Louis."
    )
    ccn: str | None = Field(
        default=None,
        pattern=r"^[0-9A-Za-z]{6,9}$",
        description=(
            "CMS Certification Number, also called the Medicare provider number. Six characters "
            "also find the branches listed under it."
        ),
    )
    npi: str | None = Field(
        default=None,
        pattern=r"^\d{10}$",
        description=(
            "10-digit National Provider Identifier. Finds only the main NPI of each enrollment, "
            "or any of its NPIs with include_details."
        ),
    )
    include_details: bool = Field(
        default=False,
        description=(
            "Add the extra NPIs and extra practice addresses of each facility, such as clinics of "
            "a hospital. The state and city filters still look at the main address only."
        ),
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")

    @model_validator(mode="after")
    def check_scope(self) -> FacilitySearch:
        if not any((self.query, self.chain, self.state, self.city, self.ccn, self.npi)):
            raise ValueError("Narrow the search with a query, chain, state, city, ccn or npi")
        if self.chain and self.facility_type != "nursing_home":
            raise ValueError("chain works with nursing_home only. Use query for other facilities")
        return self


class ServicePartySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    party: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the legal or trade name of the firm that provides the service, such as "
            "Example Pharmacy, or in the name of a person. Leave out middle names."
        ),
    )
    party_type: Literal["organization", "person"] | None = Field(
        default=None,
        description="Only organizations, or only people. Parties without a name are left out.",
    )
    service: Service | Annotated[list[Service], Field(min_length=1, max_length=10)] | None = Field(
        default=None,
        description=(
            "One service or a list. A party that provides any of them is found. "
            "operational_control, managerial_control and financial_control are kinds of control "
            "over the nursing home."
        ),
    )
    facility: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the nursing home's legal or trade name, in any order.",
    )
    chain: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the chain name that CMS gives the nursing home.",
    )
    state: str | None = _STATE
    enrollment_id: str | None = Field(
        default=None,
        pattern=r"^[OoIi]\d{14}$",
        description="Medicare enrollment ID of one nursing home, from facilities.search.",
    )
    limit: int = Field(default=20, ge=1, le=100, description="Rows to return.")
    offset: int = Field(default=0, ge=0, le=100_000, description="Rows to skip, for paging.")

    @model_validator(mode="after")
    def check_scope(self) -> ServicePartySearch:
        if not any(
            (self.party, self.service, self.facility, self.chain, self.state, self.enrollment_id)
        ):
            raise ValueError(
                "Narrow the search with a party, service, facility, chain, state or enrollment_id"
            )
        return self

    def codes(self) -> set[str]:
        asked = [self.service] if isinstance(self.service, str) else self.service or []
        return {code for code, service in _SERVICE_CODES.items() if service in asked}


_SKIPPED_WORDS = frozenset(
    "THE OF AND INC LLC LLP LP LTD CORP CORPORATION CO COMPANY PLLC PC".split()
)
_COMMON_WORDS = frozenset(
    "HEALTH HEALTHCARE CARE MEDICAL CENTER HOSPITAL SERVICES GROUP HOLDINGS MANAGEMENT".split()
)
_SHORT_FORMS = {"SAINT": "ST", "MOUNT": "MT", "FORT": "FT"}
_Runs = Callable[[Sequence[str]], list[Sequence[str]]]
_INITIALS = re.compile(r"\b[A-Z](?:\.[A-Z])+\b\.?")


def _fold(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text)
    return "".join(c for c in plain if not unicodedata.combining(c)).upper()


def _words(text: str) -> list[str]:
    """Split a name so that O'Brien, L.L.C. and Saint read the same however they are typed."""
    joined = re.sub(r"['\u2019`]", "", _fold(text))
    joined = _INITIALS.sub(lambda found: found[0].replace(".", "") + " ", joined)
    return [_SHORT_FORMS.get(word, word) for word in re.findall(r"[A-Z0-9]+", joined)]


def _pairs(words: Sequence[str]) -> list[Sequence[str]]:
    """Neighbours that may be written as one word, as in HEALTH CARE."""
    return list(pairwise(words))


def _person_runs(words: Sequence[str]) -> list[Sequence[str]]:
    """Neighbours in a person's name that may be written as one word, as in MARY ANN or DE LA CRUZ.

    An initial stays apart, so Robert A is not Roberta. O, D and L can start a name, as in O BRIEN.
    """
    runs = [words[i : i + size] for size in (2, 3) for i in range(len(words) - size + 1)]
    prefixes = ("O", "D", "L")
    return [run for run in runs if len({len(w) > 1 for w in run}) == 1 or run[0] in prefixes]


@dataclass(frozen=True, slots=True)
class _Name:
    """The words of a published name, and the neighbours that may be written as one word."""

    words: frozenset[str]
    joined: frozenset[str]

    @classmethod
    def of(cls, *texts: str | None, runs: _Runs = _pairs) -> _Name:
        split = [_words(text) for text in texts if text]
        return cls(
            frozenset(word for words in split for word in words),
            frozenset("".join(run) for words in split for run in runs(words)),
        )

    @classmethod
    def of_person(cls, first: str, middle: str, last: str) -> _Name:
        surname = last if len(middle.strip(" .")) < 2 else f"{middle} {last}"
        return cls.of(f"{first} {middle}", surname, runs=_person_runs)

    def __or__(self, other: _Name) -> _Name:
        return _Name(self.words | other.words, self.joined | other.joined)


@dataclass(frozen=True, slots=True)
class _Term:
    """A search word, and that word joined to its neighbours in the question."""

    word: str
    joined: frozenset[str]

    def whole(self, name: _Name) -> bool:
        """Match the same letters, so Health Care finds HEALTHCARE and OFallon finds O FALLON."""
        return (
            self.word in name.words
            or self.word in name.joined
            or not self.joined.isdisjoint(name.words)
            or not SAME_WORD.get(self.word, frozenset()).isdisjoint(name.words)
        )

    def starts(self, name: _Name) -> bool:
        """Match the start of a word too, so health finds healthcare and rose not primrose."""
        return self.whole(name) or (
            len(self.word) > 3 and any(have.startswith(self.word) for have in name.words)
        )


def _terms(text: str, runs: _Runs = _pairs) -> list[_Term]:
    words = _words(text)
    if not words:
        raise InvalidOptions("The search words need at least one letter or number")
    joined: dict[str, set[str]] = {word: set() for word in words}
    for run in runs(words):
        for word in run:
            joined[word].add("".join(run))
    kept = [word for word in joined if word not in _SKIPPED_WORDS] or list(joined)
    return [_Term(word, frozenset(joined[word])) for word in kept]


def _pieces(word: str) -> tuple[str, ...]:
    """Parts to ask CMS for, which looks for letters exactly as published.

    A published name can hold an apostrophe, a space or dots that the question does not, as in
    O'BRIEN, LUKE'S, HEALTH CARE and U.S. One of these parts is still whole in such a name.
    """
    if len(word) >= 8:
        return word[: len(word) // 2], word[len(word) // 2 :]
    if len(word) < 4:
        return word, ".".join(word)
    if word.endswith("S"):
        return (word[:-1], word[1:]) if len(word) > 4 else (word[:-1],)
    return (word[1:],) if len(word) > 4 or word[0] in "DO" else (word,)


def _split(word: str) -> tuple[str, ...]:
    """Spellings of a shorter word with a gap, as in RES-CARE for ResCare and VAN DYKE for VanDyke.

    CMS reads the underscore as any one character.
    """
    if word in _COMMON_WORDS or not 4 <= len(word) <= 7:
        return ()
    return tuple(f"{word[:n]}_{word[n:]}" for n in range(2, len(word) - 1))


def _sent_names(terms: Sequence[_Term], columns: tuple[str, ...]) -> list[_Where]:
    """The most telling words of an owner name, as many as fit in one address."""
    usable = {t.word for t in terms} - _SKIPPED_WORDS - set(_SHORT_FORMS.values())
    usable = {word for word in usable if len(word) > 2} or {w for w in usable if len(w) > 1}
    out: list[_Where] = []
    room = _MAX_NAME_CONDITIONS
    for word in sorted(usable, key=lambda w: (w in _COMMON_WORDS, -len(w), w)):
        tests = tuple(
            (column, _pieces(word) + (_split(word) if column in _SPACED_NAMES else ()))
            for column in columns
        )
        if (cost := sum(len(values) for _, values in tests)) <= room:
            room -= cost
            out.append(_Where(tests, contains=True))
    return out


@dataclass(frozen=True, slots=True)
class _Where:
    """One filter. It holds when any listed column has, or contains, one of its values."""

    tests: tuple[tuple[str, tuple[str, ...]], ...]
    contains: bool = False

    def params(self, key: str) -> dict[str, str | int]:
        tests = self.tests
        if self.contains:
            tests = tuple((column, (value,)) for column, values in tests for value in values)
        out: dict[str, str | int] = {}
        if len(tests) > 1:
            out[f"filter[{key}][group][conjunction]"] = "OR"
        for index, (column, values) in enumerate(tests):
            base = f"filter[{key}{index}][condition]"
            out[f"{base}[path]"] = column
            if len(values) == 1:
                out[f"{base}[operator]"] = "CONTAINS" if self.contains else "="
                out[f"{base}[value]"] = values[0]
            else:
                out[f"{base}[operator]"] = "IN"
                out |= {f"{base}[value][{n}]": value for n, value in enumerate(values)}
            if len(tests) > 1:
                out[f"{base}[memberOf]"] = key
        return out

    def holds(self, row: dict[str, str]) -> bool:
        for column, values in self.tests:
            text = _fold(row.get(column, ""))
            if text in values:
                return True
            if self.contains and any(
                re.search(re.escape(value).replace("_", "."), text) for value in values
            ):
                return True
        return False


@dataclass(frozen=True, slots=True)
class _Facility:
    row: dict[str, str]
    name: str
    names: _Name
    place: _Name
    chain: _Name
    city: str
    state: str | None

    def matches(self, terms: Sequence[_Term]) -> bool:
        in_names = [term.starts(self.names) for term in terms]
        return any(in_names) and all(
            found or term.whole(self.place) for found, term in zip(in_names, terms, strict=True)
        )


Directory = dict[str, _Facility]


def _cells(row: dict[str, JsonValue]) -> dict[str, str]:
    """CMS sends every cell as text. A number could have lost the leading zeros of an ID."""
    for column, value in row.items():
        if value is None:
            row[column] = ""
        elif not isinstance(value, str):
            raise UpstreamError(f"CMS returned a value that is not text in {column}")
    return cast(dict[str, str], row)


def _text(row: dict[str, str], column: str) -> str | None:
    return " ".join(row.get(column, "").split()) or None


def _name(row: dict[str, str], column: str) -> str | None:
    """A name to use as a heading. Some filings write N/A where there is none."""
    value = _text(row, column)
    return None if value == "N/A" else value


def _flag(row: dict[str, str], column: str) -> bool | str | None:
    value = _text(row, column)
    return {"Y": True, "N": False}.get(value or "", value)


def _date(row: dict[str, str], column: str) -> date | None:
    try:
        return date.fromisoformat(row.get(column, ""))
    except ValueError:
        return None


def _day(row: dict[str, str], column: str) -> str | None:
    """The date, or the published text when it is not one."""
    return found.isoformat() if (found := _date(row, column)) else _text(row, column)


def _percent(row: dict[str, str]) -> float | None:
    value = _text(row, "PERCENTAGE OWNERSHIP") or ""
    return float(value) if re.fullmatch(r"\d*\.?\d+", value) else None


def _full_zip(value: str) -> str:
    """Put back the leading zeros that the hospital table drops, as in 21142621 for 02114-2621."""
    if not value.isdecimal():
        return value
    return value.zfill(5 if len(value) <= 5 else 9)


def _address(row: dict[str, str], suffix: str = "") -> str | None:
    zip_code = _text(row, f"ZIP CODE{suffix}")
    if zip_code and re.fullmatch(r"\d{9}", zip_code):
        zip_code = f"{zip_code[:5]}-{zip_code[5:]}"
    region = " ".join(part for part in (_text(row, f"STATE{suffix}"), zip_code) if part)
    street = [_text(row, f"ADDRESS LINE {n}{suffix}") for n in (1, 2)]
    return ", ".join(p for p in (*street, _text(row, f"CITY{suffix}"), region) if p) or None


_TRUST = re.compile(r"\b(?:TRUST(?:S|EE)?|TRS?|TTEE)\b|(?<!REAL )\bESTATE\b")
_COMPANY = re.compile(
    r"\b(?:INC|LLC|LLP|LP|LTD|CORP|CORPORATION|CO|COMPANY|ENTERPRISES|BANK|N\.?A)\b\.?$"
    r"|\b(?:HOSPITALS?|AUTHORITY|COUNTY|STATE|REAL ESTATE)\b"
)
_PARTY_NOTE = (
    "Each nursing home reports what a party does for it. A party can be a firm, an officer or a "
    "manager. Under roles_in_service_parties CMS gives a party another party_pac_id at each "
    "facility, so match it by name."
)
_NAMELESS = "CMS published this row without a name."
_ONE_PERSON = re.compile(r"(?:INDIVIDUAL|PERSON|PERSONAL|SOLE PROP\w*)\b")
_PERSON_NAME = re.compile(
    r"(?:[A-Z]{3,} [A-Z]\.?|JOHN|DAVID|MICHAEL|ROBERT|JAMES|WILLIAM|MARK|THOMAS|RICHARD|JENNIFER"
    r"|DANIEL|MATTHEW|CHRISTOPHER|BRIAN|STEVEN|JOSEPH|JEFFREY|MARY|TIMOTHY|CHARLES|LISA|KEVIN"
    r"|ANDREW|SUSAN|JASON|PAUL|ERIC|ELIZABETH|STEPHEN|GREGORY|KIMBERLY|PATRICIA|AMY|KAREN|LINDA"
    r"|LAURA|KENNETH|RONALD|ANTHONY|BENJAMIN|PETER|BARBARA|EDWARD|MARIA|NANCY|SAMUEL|SARAH|ANDREA"
    r") [A-Z'-]{3,}(?:,? (?:MD|DO|RN|CPA|JR|SR))?"
)


def _owner_label(row: dict[str, str]) -> str | None:
    """Say when an organization is a trust or may be one person. CMS does not mark homes."""
    if row["TYPE - OWNER"] != "O":
        return None
    name = _fold(_owner_name(row) or "")
    other = _fold(row["OTHER TYPE TEXT - OWNER"])
    if _COMPANY.search(name) or _flag(row, "FINANCIAL INSTITUTION - OWNER") is True:
        return None
    if _flag(row, "TRUST OR TRUSTEE - OWNER") is True or _TRUST.search(f"{name} / {other}"):
        return "This owner is a trust or an estate. Its address may be a home."
    if _ONE_PERSON.match(other) or _PERSON_NAME.fullmatch(name):
        return "This owner may be one person. Its address may be a home."
    return None


@dataclass(frozen=True, slots=True)
class _File:
    """A file that CMS lists beside a table."""

    name: JsonValue
    url: str

    @property
    def released(self) -> dict[str, JsonValue]:
        stamp = re.search(r"_(\d{4})\.(\d{2})\.(\d{2})\.\w+$", self.url)
        return {"file": self.name, "file_date": "-".join(stamp.groups()) if stamp else None}


def _csv_rows(content: bytes, needed: Sequence[str], name: str) -> list[dict[str, str]]:
    """Read a CMS file so that its rows look like those of the data service."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("cp1252", "replace")
    reader = csv.reader(io.StringIO(text, newline=""))
    head = next(reader, [])
    if missing := [column for column in needed if column not in head]:
        raise UpstreamError(f"CMS changed its {name} file. Missing: {missing}")
    days = [column for column in head if "DATE" in column or column == "EFCTV DT"]
    rows = []
    for cells in reader:
        if len(cells) != len(head):
            raise UpstreamError(f"CMS returned a damaged {name} file")
        row = dict(zip(head, cells, strict=True))
        for column in days:
            row[column] = re.sub(r"^(\d\d)/(\d\d)/(\d{4})$", r"\3-\1-\2", row[column])
        rows.append(row)
    if not rows:
        raise UpstreamError(f"CMS returned an empty {name} file")
    return rows


def _unzip(content: bytes, pattern: str) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            for info in archive.infolist():
                if re.search(pattern, info.filename) and info.file_size <= _MAX_FILE_BYTES:
                    return archive.read(info)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as error:
        raise UpstreamError("CMS returned a ZIP file that cannot be read") from error
    raise UpstreamError(f"CMS changed its ZIP file. Missing: {pattern}")


_Rows = dict[str, list[dict[str, str]]]


def _grouped(rows: list[dict[str, str]]) -> _Rows:
    out: _Rows = {}
    for row in rows:
        out.setdefault(row["ENROLLMENT ID"], []).append(row)
    return out


def _npis(rows: _Rows, enrollment: str) -> list[JsonValue]:
    return [row["NPI"] for row in rows.get(enrollment, [])]


@dataclass(frozen=True, slots=True)
class _Sales:
    """The changes of one kind of facility, newest first. A ZIP file holds the owners too."""

    rows: list[dict[str, str]]
    source: _Table | _File
    owners: _Rows | None = None


@dataclass(slots=True)
class _Party:
    """What one party does for one nursing home. Tuples, because there are 90,000 of these."""

    name: str | None
    person: bool  # False also when CMS gives no name
    services: list[tuple[str | None, ...]]
    roles: list[tuple[str | None, ...]]
    other_name: str | None = None
    trade_name: str | None = None

    @property
    def shown(self) -> str | None:
        return self.name or self.other_name or self.trade_name

    @property
    def kind(self) -> str | None:
        return None if not self.shown else "person" if self.person else "organization"

    def details(self) -> dict[str, JsonValue]:
        return {
            "name_in_party_file": self.other_name,
            "services": [
                {
                    "service": _SERVICE_CODES.get(code or ""),
                    "service_code": code,
                    "service_text": text,
                    "since": since,
                }
                for code, text, since in self.services
            ],
            "roles_in_service_parties": [
                {
                    "party": party,
                    "party_pac_id": pac_id,
                    "role_code": code,
                    "role_text": text,
                    "since": since,
                }
                for party, pac_id, code, text, since in self.roles
            ],
        }


_Parties = dict[tuple[str, str], _Party]
_NO_PARTY = _Party(None, False, [], [])


def _parties(
    services: list[dict[str, str]], roles: list[dict[str, str]], trading: list[dict[str, str]]
) -> _Parties:
    out: _Parties = {}

    def party(row: dict[str, str]) -> _Party:
        key = row["ENROLLMENT ID"], row["ASSOCIATE ID - OWNER"]
        if key not in out:
            company = _name(row, _ORG_NAMES[0])
            person = _joined(row, ("FIRST NAME - OWNER", "LAST NAME - OWNER"))
            out[key] = _Party(company or person, not company and person is not None, [], [])
        return out[key]

    names: dict[tuple[str, str], str | None] = {}
    for row in services:
        service = (_text(row, "ADDP SRVCS TYPE CD"), _text(row, "ADDP SRVCS TYPE DESC"))
        party(row).services.append((*service, _day(row, "EFCTV DT")))
    for row in roles:
        name = _text(row, "ADDP SUB ORG NAME") or _joined(
            row, ("ADDP SUB FIRST NAME", "ADDP SUB LAST NAME")
        )
        pac_id = row["ADDP PECOS ASCT CNTL ID"]
        found = (name, pac_id, _text(row, "SUB ROLE CD"), _text(row, "SUB ROLE DESC"))
        party(row).roles.append((*found, _day(row, "EFCTV DT")))
        # CMS leaves some names blank in one file and gives them for the same ID in another.
        names[row["ENROLLMENT ID"], pac_id] = name
    for key, name in names.items():
        out.setdefault(key, _Party(None, False, [], [])).other_name = name
    # The two files have no trade names. Many firms are only known by one.
    for row in trading:
        if firm := out.get((row["ENROLLMENT ID"], row["ASSOCIATE ID - OWNER"])):
            firm.trade_name = _name(row, _ORG_NAMES[1])
    return out


def _directory(rows: list[dict[str, str]]) -> Directory:
    out: Directory = {}
    for row in rows:
        legal = _text(row, "ORGANIZATION NAME") or ""
        names = [
            _name(row, "NURSING HOME PROVIDER NAME"),
            _name(row, "DOING BUSINESS AS NAME"),
            legal,
        ]
        out[row["ENROLLMENT ID"]] = _Facility(
            row=row | {"ZIP CODE": _full_zip(row["ZIP CODE"])},
            name=next((name for name in names if name), row["ENROLLMENT ID"]),
            names=_Name.of(*names),
            place=_Name.of(row["CITY"]),
            chain=_Name.of(row.get("AFFILIATION ENTITY NAME")),
            city="".join(_words(row["CITY"])),
            state=_text(row, "STATE") or _text(row, "ENROLLMENT STATE"),
        )
    return out


def _owner_filter(options: OwnerSearch, places: Directory) -> Callable[[dict[str, str]], bool]:
    """The whole question, checked row by row after CMS has narrowed it down."""
    terms = _terms(options.owner) if options.owner else []
    person_terms = _terms(options.owner, _person_runs) if options.owner else []
    codes = {code for role in options.role_list() for code in _ROLE_CODES[role]}
    kind = {"organization": "O", "person": "I", None: None}[options.owner_type]
    state = options.state.upper() if options.state else None

    def named(row: dict[str, str]) -> bool:
        if row["TYPE - OWNER"] == "I":
            person = _Name.of_person(*(row[column] for column in _PERSON_NAMES))
            return all(term.whole(person) for term in person_terms)
        return any(
            all(term.starts(name) for term in terms)
            for name in (_Name.of(row[column]) for column in _ORG_NAMES)
        )

    def keep(row: dict[str, str]) -> bool:
        place = places.get(row["ENROLLMENT ID"])
        percent = _percent(row) if options.min_percent else None
        return (
            (kind is None or row["TYPE - OWNER"] == kind)
            and (not codes or row["ROLE CODE - OWNER"] in codes)
            and all(_flag(row, column) is want for column, want in options.flags().items())
            and (state is None or (place is not None and place.state == state))
            and (options.min_percent is None or (percent or 0) >= options.min_percent)
            and (not terms or named(row))
        )

    return keep


def _owner_name(row: dict[str, str]) -> str | None:
    if row["TYPE - OWNER"] == "O":
        return _name(row, _ORG_NAMES[0]) or _name(row, _ORG_NAMES[1])
    return _joined(row, _PERSON_NAMES)


def _joined(row: dict[str, str], columns: Sequence[str]) -> str | None:
    return " ".join(part for column in columns if (part := _text(row, column))) or None


def _stake_order(row: dict[str, str]) -> tuple[object, ...]:
    """Owners first, then by stake and name."""
    code = row["ROLE CODE - OWNER"]
    role = _ROLE_OF.get(code)
    rank = _ROLE_RANK[role] if role else len(_ROLE_RANK)
    name = _owner_name(row)
    within = (code not in _DIRECT, -(_percent(row) or 0), name is None, name or "")
    return (rank, *within, row["ASSOCIATE ID - OWNER"], code)


def _owner_facts(row: dict[str, str]) -> dict[str, JsonValue]:
    code = row["ROLE CODE - OWNER"]
    organization = row["TYPE - OWNER"] == "O"
    name = _owner_name(row)
    kinds = {**_ORG_TYPES, **_NURSING_ORG_TYPES}
    types: list[JsonValue] = [label for c, label in kinds.items() if _flag(row, c) is True]
    if other := _text(row, "OTHER TYPE TEXT - OWNER"):
        types.append(other)
    percent = _percent(row)
    return {
        "owner": name,
        "owner_note": _owner_label(row) if name else _NAMELESS,
        "owner_type": "organization" if organization else "person",
        "owner_trade_name": _text(row, _ORG_NAMES[1]) if organization else None,
        "owner_title": _text(row, "TITLE - OWNER"),
        "role": _ROLE_OF.get(code),
        "role_code": code,
        "role_text": _text(row, "ROLE TEXT - OWNER"),
        "percent": _text(row, "PERCENTAGE OWNERSHIP") if percent is None else percent,
        "since": _day(row, "ASSOCIATION DATE - OWNER"),
        "owner_address": _address(row, " - OWNER"),
        "organization_types": types,
        "private_equity": _flag(row, "PRIVATE EQUITY COMPANY - OWNER"),
        "reit": _flag(row, "REIT - OWNER"),
        "holding_company": _flag(row, "HOLDING COMPANY - OWNER"),
        "parent_company": _flag(row, "PARENT COMPANY - OWNER"),
        "created_to_buy_facility": _flag(row, "CREATED FOR ACQUISITION - OWNER"),
        "owned_by_others": _flag(row, "OWNED BY ANOTHER ORG OR IND - OWNER"),
        "pac_id": row["ASSOCIATE ID - OWNER"],
    }


def _side_owners(rows: list[dict[str, str]]) -> list[JsonValue]:
    """The owners of a buyer or a seller, without the facts that this CMS file does not hold."""
    lacking = _CHANGE_OWNERS_LACK.values()
    return [
        {key: value for key, value in _owner_facts(row).items() if key not in lacking}
        for row in sorted(rows, key=_stake_order)
    ]


def _file_note(released: dict[str, JsonValue]) -> str:
    if released["file_date"]:
        return f" CMS dated this file {released['file_date']}."
    return " CMS did not give a file date for this read."


def _hospital_ccns(rows: list[dict[str, str]], places: Directory) -> int:
    """Count hospitals once each. The CCN of a unit has a letter among its first six characters."""
    ccns = {place.row["CCN"][:6] for row in rows if (place := places.get(row["ENROLLMENT ID"]))}
    return sum(re.fullmatch(r"\d{6}", ccn) is not None for ccn in ccns)


def _owner_note(
    options: OwnerSearch,
    places: Directory,
    ids: list[str] | None,
    roles: Counter[str],
    chosen: list[dict[str, str]],
    released: dict[str, JsonValue],
) -> str:
    total = roles.total()
    note = (
        "Each facility reports its own owners to Medicare. Most owner roles cover stakes of 5 "
        "percent or more, so smaller owners may be missing. Percents can add up to more than "
        "100. CMS leaves some names blank."
    )
    if options.facility_type == "hospital":
        note += (
            " One hospital can have several enrollments, one for each certified unit. "
            "hospital_ccn_count leaves out the units."
        )
    if options.flags():
        note += (
            " Private equity, REIT and holding company marks are self-reported. Some such owners "
            "are not marked, and some marked owners are not that kind of company. Check the name."
        )
        if total and roles["owner"] < total:
            note += f" Only {roles['owner']:,} of these {total:,} rows are owners. See role."
    if any(row["TYPE - OWNER"] == "I" and not _address(row, " - OWNER") for row in chosen):
        note += " CMS publishes no address for people, only for organizations."
    if any(row["TYPE - OWNER"] == "O" and not _address(row, " - OWNER") for row in chosen):
        note += " CMS left the address of some organizations here blank."
    dates = [day for row in chosen if (day := _day(row, "ASSOCIATION DATE - OWNER"))]
    file_year = str(released["file_date"] or "9999")[:4]
    if any(day < "1850" or day[:4] > file_year for day in dates):
        note += " Some start dates here look like typing errors in the filing."
    if total:
        return note
    if options.enrollment_id and options.enrollment_id.upper() not in places:
        return "No current enrollment of this facility type has this ID. " + note
    if ids == []:
        return (
            "No current Medicare enrollment has a facility with these words. Try fewer words or "
            "the legal name. "
        ) + note
    return "No published row fits this search. Drop a filter or change the words. " + note


class CmsOwnershipAdapter(SourceAdapter):
    provider_id = "cms-ownership"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._settings = settings
        self._page_rows = max(1, min(_PAGE_ROWS, settings.max_response_bytes // _ROW_BYTES))
        self._memory = Memory()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {
            "owners.search",
            "ownership_changes.search",
            "facilities.search",
            "service_parties.search",
        }

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CMS Health Facility Ownership",
            description=(
                "Find who owns and runs US hospitals, nursing homes, hospices, home health "
                "agencies and clinics, which of them were sold, and which firms provide services "
                "to nursing homes."
            ),
            homepage=_OWNERS["hospital"].page,
            license="U.S. Government work; ownership facts are reported by each facility",
            attribution="Centers for Medicare & Medicaid Services (CMS)",
            capabilities=(
                CapabilityDescriptor(
                    id="owners.search",
                    summary=(
                        "Find who owns a hospital, nursing home, hospice, home health agency or "
                        "clinic, its directors and officers, and every facility a company, "
                        "private equity firm or REIT owns."
                    ),
                    input_model=OwnerSearch,
                ),
                CapabilityDescriptor(
                    id="ownership_changes.search",
                    summary=(
                        "Find hospitals, nursing homes, hospices, home health agencies and clinics "
                        "that were sold, bought or merged, with the buyer, seller, state and date, "
                        "newest first."
                    ),
                    input_model=OwnershipChangeSearch,
                ),
                CapabilityDescriptor(
                    id="facilities.search",
                    summary=(
                        "List hospitals, nursing homes, hospices, home health agencies and "
                        "clinics by name, chain, city or state, with address, CCN and NPI."
                    ),
                    input_model=FacilitySearch,
                ),
                CapabilityDescriptor(
                    id="service_parties.search",
                    summary=(
                        "Find the firms and people that manage nursing homes or provide them "
                        "accounting, financial, administrative or clinical consulting services, by "
                        "service, state or name."
                    ),
                    input_model=ServicePartySearch,
                ),
            ),
        )

    async def _get(self, url: str, params: dict[str, str | int]) -> HttpResult:
        result = await self._http.get(
            url, params=params, allowed_hosts=ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
        )
        ensure_success(result, provider=self.provider_id)
        return result

    async def _count(self, table: _Table, params: dict[str, str | int]) -> tuple[int, int]:
        reply = as_object((await self._get(f"{table.rows}/stats", params)).json())
        found, total = optional_int(reply.get("found_rows")), optional_int(reply.get("total_rows"))
        if found is None or total is None:
            raise UpstreamError("CMS did not return found_rows and total_rows")
        return found, total

    async def _page(
        self, table: _Table, params: dict[str, str | int], offset: int, needed: Sequence[str]
    ) -> list[dict[str, str]]:
        page: dict[str, str | int] = {"size": self._page_rows, "offset": offset}
        result = await self._get(table.rows, params | page)
        reply = await asyncio.to_thread(result.json)
        rows = [_cells(as_object(row)) for row in as_list(reply)]
        if rows and (missing := [column for column in needed if column not in rows[0]]):
            raise UpstreamError(f"CMS changed its {table.slug} table. Missing: {missing}")
        return rows

    async def _pull(
        self,
        table: _Table,
        needed: Sequence[str],
        where: Sequence[_Where] = (),
        *,
        extra: Sequence[str] = (),
        max_rows: int | None = None,
    ) -> list[dict[str, str]]:
        """Read every row that passes the filters, and prove that CMS applied them."""
        filters: dict[str, str | int] = {}
        for index, condition in enumerate(where):
            filters |= condition.params(f"g{index}x")
        select = filters | ({"column": ",".join((*needed, *extra))} if where else {})
        (found, total), rows = await asyncio.gather(
            self._count(table, filters), self._page(table, select, 0, needed)
        )
        if total == 0:
            raise UpstreamError(f"CMS returned an empty {table.slug} table")
        if where and found == total:
            raise UpstreamError(
                f"CMS ignored the filter on its {table.slug} table. A column may have changed"
            )
        if max_rows is not None and found > max_rows:
            raise InvalidOptions(
                f"These words fit about {found:,} rows, which is too many. Add a more distinctive "
                "owner name, a role, a facility or a flag such as private_equity"
            )
        rest = await asyncio.gather(
            *(
                self._page(table, select, offset, needed)
                for offset in range(self._page_rows, found, self._page_rows)
            )
        )
        rows = [row for page in (rows, *rest) for row in page]
        if len(rows) != found:
            raise UpstreamError(
                f"CMS counted {found:,} rows in {table.slug} but returned {len(rows):,}. Try again"
            )
        if not all(condition.holds(row) for row in rows for condition in where):
            raise UpstreamError(f"CMS returned rows from {table.slug} that do not fit the filter")
        return rows

    async def _places(self, kind: FacilityType) -> Directory:
        async def build() -> Directory:
            rows = await self._pull(_ENROLLMENTS[kind], _ENROLLMENT_COLUMNS)
            return await asyncio.to_thread(_directory, rows)

        return await self._memory.remember(f"places:{kind}", build)

    async def _files(self, table: _Table) -> list[_File]:
        """The newest files that CMS lists beside a table."""

        async def build() -> list[_File]:
            reply = await self._get(f"{_API}/dataset-resources/{table.uuid}", {})
            files = [as_object(f) for f in as_list(as_object(reply.json()).get("data"))]
            return [_File(f.get("name"), str(f.get("downloadURL") or "")) for f in files]

        return await self._memory.remember(f"files:{table.uuid}", build)

    async def _released(self, table: _Table) -> dict[str, JsonValue]:
        """Name and date of the release in use, read from the file list CMS keeps per table."""
        missing: dict[str, JsonValue] = {"file": None, "file_date": None}
        # The rows are still good without a date, and the note says that it is missing.
        files = await if_read(self._files(table)) or []
        found = (f.released for f in files if f.url.endswith(".csv") and f.released["file_date"])
        return next(found, missing)

    async def _listed(self, table: _Table, pattern: str) -> _File:
        for file in await self._files(table):
            if re.search(rf"/{pattern}[^/]*\.(?:csv|zip)$", file.url):
                return file
        raise UpstreamError(f"CMS no longer lists its {pattern} file beside {table.slug}")

    async def _read(self, file: _File) -> bytes:
        found = await read_file(
            self._http,
            self._settings,
            provider=self.provider_id,
            url=file.url,
            allowed_hosts=ALLOWED_HOSTS,
            max_bytes=_MAX_FILE_BYTES,
        )
        return found.content

    async def _extra(
        self, table: _Table, pattern: str, needed: Sequence[str]
    ) -> tuple[_Rows, _File]:
        """The rows of a file listed beside a table, by enrollment."""

        async def build() -> tuple[_Rows, _File]:
            file = await self._listed(table, pattern)
            content = await self._read(file)
            rows = await asyncio.to_thread(lambda: _grouped(_csv_rows(content, needed, pattern)))
            return rows, file

        # A key without the release, so that a new release takes the place of the old one.
        return await self._memory.remember(f"extra:{table.uuid}:{pattern}", build)

    async def _parties(self) -> tuple[_Parties, list[_File]]:
        async def build() -> tuple[_Parties, list[_File]]:
            table = _OWNERS["nursing_home"]
            files = [
                await self._listed(table, pattern)
                for pattern in (r"SNF_Owners?_ADP_Service", r"SNF_Owners?_ADP_Association")
            ]
            trade_name = _ORG_NAMES[1]
            services, roles, trading = await asyncio.gather(
                self._read(files[0]),
                self._read(files[1]),
                self._pull(
                    table,
                    ("ENROLLMENT ID", "ASSOCIATE ID - OWNER", trade_name),
                    # CMS reads the underscore as any one character, so this skips blanks.
                    [_Where(((trade_name, ("_",)),), contains=True)],
                ),
            )
            parties = await asyncio.to_thread(
                lambda: _parties(
                    _csv_rows(services, _SERVICE_COLUMNS, "ADP services"),
                    _csv_rows(roles, _PARTY_ROLE_COLUMNS, "ADP associations"),
                    trading,
                )
            )
            return parties, files

        return await self._memory.remember("parties", build)

    async def _of(
        self, table: _Table, needed: Sequence[str], ids: Sequence[str]
    ) -> list[dict[str, str]]:
        """Every row of these enrollments."""
        starts = range(0, len(ids), _IDS_PER_REQUEST)
        parts = await asyncio.gather(
            *(
                self._pull(
                    table,
                    needed,
                    [_Where((("ENROLLMENT ID", tuple(ids[start : start + _IDS_PER_REQUEST])),))],
                )
                for start in starts
            )
        )
        return [row for part in parts for row in part]

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "owners.search" and isinstance(options, OwnerSearch):
            return await self._owners(options)
        if capability_id == "ownership_changes.search" and isinstance(
            options, OwnershipChangeSearch
        ):
            return await self._changes(options)
        if capability_id == "facilities.search" and isinstance(options, FacilitySearch):
            return await self._facilities(options)
        if capability_id == "service_parties.search" and isinstance(options, ServicePartySearch):
            return await self._service_parties(options)
        raise UpstreamError(f"{self.provider_id} has no {capability_id}")

    def _result(
        self,
        key: str,
        rows: list[JsonValue],
        items: list[Primitive],
        total: int,
        offset: int,
        released: dict[str, JsonValue],
        note: str,
        tables: Sequence[_Table],
        extra: dict[str, JsonValue] | None = None,
        files: Sequence[_File] = (),
    ) -> AdapterResult:
        end = offset + len(rows)
        return AdapterResult(
            data={
                key: rows,
                "count": len(rows),
                "total": total,
                **(extra or {}),
                **released,
                "note": note + _file_note(released),
            },
            primitives=items,
            source_urls=[
                *(url for table in tables for url in (table.page, table.rows)),
                *(file.url for file in files),
            ],
            page=Page(total=total, next_cursor=str(end) if rows and end < total else None),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    # owners.search

    def _sent_owner_filters(self, options: OwnerSearch) -> list[_Where]:
        columns = {
            "organization": _ORG_NAMES,
            "person": _PERSON_NAMES,
            None: (*_ORG_NAMES, *_PERSON_NAMES),
        }[options.owner_type]
        out = _sent_names(_terms(options.owner), columns) if options.owner else []
        out += [
            _Where(((column, ("Y" if want else "N",)),)) for column, want in options.flags().items()
        ]
        # A false flag alone fits most of the table, so it cannot carry a search.
        if not options.owner and True not in options.flags().values():
            return []
        if out and (roles := options.role_list()):
            codes = tuple(code for role in roles for code in _ROLE_CODES[role])
            out.append(_Where((("ROLE CODE - OWNER", codes),)))
        return out

    async def _owners(self, options: OwnerSearch) -> AdapterResult:
        kind = options.facility_type
        table = _OWNERS[kind]
        extra = tuple(_NURSING_ORG_TYPES) if kind == "nursing_home" else ()
        needed = (*_OWNER_COLUMNS, *extra)
        released_task = asyncio.create_task(self._released(table))
        try:
            places, ids = await self._owner_scope(options)
            sent = self._sent_owner_filters(options)
            rows: list[dict[str, str]] = []
            if ids is not None and len(ids) <= _MAX_FACILITIES:
                rows = await self._of(table, needed, ids)
            elif sent:
                rows = await self._pull(table, needed, sent, max_rows=_MAX_OWNER_ROWS)
                if ids is not None:
                    wanted = set(ids)
                    rows = [row for row in rows if row["ENROLLMENT ID"] in wanted]
            elif ids is not None:
                raise InvalidOptions(
                    f"{len(ids):,} facilities fit these words. Add a state, a city or more of the "
                    "name, or find the enrollment_id with facilities.search"
                )
            else:
                raise InvalidOptions("Add a longer or more distinctive word to the owner name")
            released = await released_task
        finally:
            released_task.cancel()
        read = await if_read(self._parties()) if options.include_details else None
        parties, files = read or (None, [])
        return await asyncio.to_thread(
            self._owner_result, options, places, ids, rows, released, parties, files
        )

    async def _owner_scope(self, options: OwnerSearch) -> tuple[Directory, list[str] | None]:
        places = await self._places(options.facility_type)
        one = options.enrollment_id.upper() if options.enrollment_id else None
        if not options.facility:
            return places, None if one is None else [one] if one in places else []
        terms = _terms(options.facility)
        state = options.state.upper() if options.state else None
        return places, [
            enrollment
            for enrollment, place in places.items()
            if one in (None, enrollment)
            and (state is None or place.state == state)
            and place.matches(terms)
        ]

    def _owner_result(
        self,
        options: OwnerSearch,
        places: Directory,
        ids: list[str] | None,
        rows: list[dict[str, str]],
        released: dict[str, JsonValue],
        parties: _Parties | None,
        files: list[_File],
    ) -> AdapterResult:
        rows = list(filter(_owner_filter(options, places), rows))

        def order(row: dict[str, str]) -> tuple[object, ...]:
            place = places.get(row["ENROLLMENT ID"])
            facility = (place.name if place else row["ORGANIZATION NAME"], row["ENROLLMENT ID"])
            rank, *within = _stake_order(row)
            # One facility reads best as a list of its people. One owner reads best by stake.
            return (*facility, rank, *within) if ids is not None else (rank, *facility, *within)

        rows.sort(key=order)
        roles = Counter(_ROLE_OF.get(row["ROLE CODE - OWNER"], "unlisted") for row in rows)
        chosen = rows[options.offset : options.offset + options.limit]
        table = _OWNERS[options.facility_type]
        built = [
            self._owner(row, places.get(row["ENROLLMENT ID"]), table, parties) for row in chosen
        ]
        extra: dict[str, JsonValue] = {
            "enrollment_count": len({row["ENROLLMENT ID"] for row in rows}),
            "rows_by_role": dict(roles.most_common()),
        }
        if options.facility_type == "hospital":
            extra["hospital_ccn_count"] = _hospital_ccns(rows, places)
        note = _owner_note(options, places, ids, roles, chosen, released)
        if options.include_details and parties is None:
            note += " The files of further facts about each party could not be read just now."
        return self._result(
            "owners",
            [facts for facts, _ in built],
            [item for _, item in built],
            len(rows),
            options.offset,
            released,
            note if parties is None else f"{note} {_PARTY_NOTE}",
            (table, _ENROLLMENTS[options.facility_type]),
            extra,
            files,
        )

    def _owner(
        self, row: dict[str, str], place: _Facility | None, table: _Table, parties: _Parties | None
    ) -> tuple[JsonValue, Primitive]:
        enrollment, pac_id = row["ENROLLMENT ID"], row["ASSOCIATE ID - OWNER"]
        code = row["ROLE CODE - OWNER"]
        organization = row["TYPE - OWNER"] == "O"
        name = _owner_name(row)
        role_text = _text(row, "ROLE TEXT - OWNER")
        facility = place.name if place else _text(row, "ORGANIZATION NAME")
        address = _address(row, " - OWNER")
        url = table.record(enrollment=enrollment, owner=pac_id)
        facts: dict[str, JsonValue] = {
            "facility": facility,
            "facility_legal_name": _text(row, "ORGANIZATION NAME"),
            "facility_city": _text(place.row, "CITY") if place else None,
            "facility_state": place.state if place else None,
            "ccn": _text(place.row, "CCN") if place else None,
            "npi": _text(place.row, "NPI") if place else None,
            "enrollment_id": enrollment,
            "facility_pac_id": _text(row, "ASSOCIATE ID"),
            **_owner_facts(row),
            "record_url": url,
        }
        if parties is not None:
            facts |= parties.get((enrollment, pac_id), _NO_PARTY).details()
        shown = name or f"Name not published (PAC ID {pac_id})"
        key = f"{self.provider_id}:{enrollment}:{pac_id}:{code}"
        identifiers = {"cms_enrollment_id": enrollment, "pac_id": pac_id}
        summary = f"{role_text or 'Role not given'} at {facility}"
        if organization:
            return facts, Organization(
                id=key,
                provider=self.provider_id,
                title=shown,
                summary=summary,
                name=shown,
                legal_name=_text(row, _ORG_NAMES[0]),
                headquarters=address,
                identifiers=identifiers,
                url=url,
                attributes=facts,
            )
        return facts, Person(
            id=key,
            provider=self.provider_id,
            title=shown,
            summary=summary,
            name=shown,
            given_name=_text(row, _PERSON_NAMES[0]),
            family_name=_text(row, _PERSON_NAMES[2]),
            roles=[text for text in (role_text, _text(row, "TITLE - OWNER")) if text],
            affiliations=[facility] if facility else [],
            identifiers=identifiers,
            url=url,
            attributes=facts,
        )

    # ownership_changes.search

    async def _changes(self, options: OwnershipChangeSearch) -> AdapterResult:
        kind = options.facility_type
        sales, places = await asyncio.gather(
            self._memory.remember(f"changes:{kind}", lambda: self._sales(kind)), self._places(kind)
        )
        rows, source = sales.rows, sales.source
        tables, files = [_ENROLLMENTS[kind]], []
        if isinstance(source, _Table):
            tables.insert(0, source)
            released = await self._released(source)
        else:
            files.append(source)
            released = source.released
        terms = _terms(options.query) if options.query else []

        def named(row: dict[str, str], place: _Facility | None) -> bool:
            buyer, seller = (
                _Name.of(
                    row[f"ORGANIZATION NAME - {side}"], row[f"DOING BUSINESS AS NAME - {side}"]
                )
                for side in _SIDES
            )
            names = (buyer | place.names if place else buyer, seller)
            return any(all(term.starts(name) for term in terms) for name in names)

        def fits(row: dict[str, str]) -> bool:
            day = _date(row, "EFFECTIVE DATE")
            place = places.get(row["ENROLLMENT ID - BUYER"])
            return (
                (options.state is None or self._change_state(row, place) == options.state.upper())
                and (not options.from_date or (day or date.min) >= options.from_date)
                and (not options.to_date or (day or date.max) <= options.to_date)
                and options.change_type in (None, _CHANGE_TYPES.get(row["CHOW TYPE CODE"]))
                and (not terms or named(row, place))
            )

        found = await asyncio.to_thread(lambda: [row for row in rows if fits(row)])
        chosen = found[options.offset : options.offset + options.limit]
        sides: tuple[_Rows, _Rows] | None = None
        read = await if_read(self._sides(kind, sales, chosen)) if options.include_details else None
        if read:
            owners, npis, file = read
            sides = owners, npis
            files.append(file)
            if sales.owners is None:
                tables.append(_CHANGE_OWNERS[kind])
        built = [
            self._change(row, places.get(row["ENROLLMENT ID - BUYER"]), source, sides)
            for row in chosen
        ]
        newest, oldest = _day(rows[0], "EFFECTIVE DATE"), _day(rows[-1], "EFFECTIVE DATE")
        note = (
            "Facilities report these changes to Medicare. A change can be a sale or a new lease. "
            "CMS gives no price. A sale of the parent company's shares may not appear. One deal "
            "can fill several rows, one for each certified unit. This file holds changes that took "
            f"effect from {oldest} to {newest}. Earlier and later ones are not in it."
        )
        if sides:
            note += (
                " buyer_owners and seller_owners list who owns or runs each side in its Medicare "
                "enrollment. These lists show who was there when CMS made the file, not on the day "
                "of the change. See since. CMS gives no private equity or REIT marks in them."
            )
        elif options.include_details:
            note += " The owners and extra NPIs of each side could not be read just now."
        if not found:
            note = "No published change fits this search. " + note
        return self._result(
            "changes",
            [facts for facts, _ in built],
            [item for _, item in built],
            len(found),
            options.offset,
            released,
            note,
            tables,
            {"oldest_change_in_file": oldest, "newest_change_in_file": newest},
            files,
        )

    async def _sales(self, kind: FacilityType) -> _Sales:
        if table := _CHANGES.get(kind):
            sales = _Sales(await self._pull(table, _CHANGE_COLUMNS), table)
        else:
            file = await self._listed(_ENROLLMENTS[kind], f"{_FILE_PREFIX[kind]}_CHOW")
            content = await self._read(file)

            def parse() -> _Sales:
                rows = _csv_rows(_unzip(content, r"_CHOW_[\d.]+csv$"), _CHANGE_COLUMNS, "changes")
                owners = _csv_rows(
                    _unzip(content, r"_CHOW_Owners_[\d.]+csv$"), _CHANGE_OWNER_COLUMNS, "owners"
                )
                return _Sales(rows, file, _grouped(owners))

            sales = await asyncio.to_thread(parse)
        # Newest first. The IDs settle ties so that pages never overlap.
        keys = ("EFFECTIVE DATE", "ENROLLMENT ID - BUYER", "ENROLLMENT ID - SELLER")
        sales.rows.sort(key=lambda row: [row[k] for k in keys], reverse=True)
        return sales

    async def _sides(
        self, kind: FacilityType, sales: _Sales, rows: list[dict[str, str]]
    ) -> tuple[_Rows, _Rows, _File]:
        """The owners and the extra NPIs of these buyers and sellers, by enrollment."""
        prefix = _FILE_PREFIX[kind]
        if sales.owners is not None:
            npis, file = await self._extra(
                _ENROLLMENTS[kind], f"{prefix}_Additional_NPIs", _NPI_COLUMNS
            )
            return sales.owners, npis, file
        ids = sorted({row[f"ENROLLMENT ID - {side}"] for row in rows for side in _SIDES} - {""})
        owners, (npis, file) = await asyncio.gather(
            self._of(_CHANGE_OWNERS[kind], _CHANGE_OWNER_COLUMNS, ids),
            self._extra(_CHANGES[kind], f"{prefix}_CHOW_NPIs", _NPI_COLUMNS),
        )
        return _grouped(owners), npis, file

    @staticmethod
    def _change_state(row: dict[str, str], place: _Facility | None) -> str | None:
        # Buyers and sellers are sometimes enrolled from a head office in another state.
        if place and _CHANGE_TYPES.get(row["CHOW TYPE CODE"]) == "change_of_ownership":
            return place.state
        return _text(row, "ENROLLMENT STATE - BUYER") or _text(row, "ENROLLMENT STATE - SELLER")

    def _change(
        self,
        row: dict[str, str],
        place: _Facility | None,
        source: _Table | _File,
        sides: tuple[_Rows, _Rows] | None,
    ) -> tuple[JsonValue, Primitive]:
        kind = _CHANGE_TYPES.get(row["CHOW TYPE CODE"])
        buyer_id, seller_id = row["ENROLLMENT ID - BUYER"], row["ENROLLMENT ID - SELLER"]
        buyer = _text(row, "ORGANIZATION NAME - BUYER")
        seller = _text(row, "ORGANIZATION NAME - SELLER")
        buyer_trade = _name(row, "DOING BUSINESS AS NAME - BUYER")
        seller_trade = _name(row, "DOING BUSINESS AS NAME - SELLER")
        # After a merger the buyer's enrollment describes the buyer's own facility.
        merged = kind in ("acquisition_merger", "consolidation")
        listed = (
            None
            if place is None
            else _name(place.row, "NURSING HOME PROVIDER NAME")
            or _name(place.row, "DOING BUSINESS AS NAME")
        )
        facility = seller_trade if merged else listed or buyer_trade or seller_trade
        address = _address(place.row) if place and not merged else None
        state = self._change_state(row, place)
        day, started = _day(row, "EFFECTIVE DATE"), _date(row, "EFFECTIVE DATE")
        # There is no page for one row of a ZIP file.
        url = (
            source.record(buyer=buyer_id, seller=seller_id)
            if isinstance(source, _Table)
            else source.url
        )
        new, old = buyer or "Buyer not named", seller or "seller not named"
        if merged:
            name = f"{new} acquired {facility or old}"
            name += f" from {old}" if facility and facility != old and new != old else ""
        else:
            name = f"{new} took over {facility or 'a facility'} from {old}"
        facts: dict[str, JsonValue] = {
            "facility": facility,
            "facility_state": state,
            "facility_address": address,
            "effective_date": day,
            "change_type": kind,
            "change_type_text": _text(row, "CHOW TYPE TEXT"),
            "buyer": buyer,
            "buyer_trade_name": _text(row, "DOING BUSINESS AS NAME - BUYER"),
            "seller": seller,
            "seller_trade_name": _text(row, "DOING BUSINESS AS NAME - SELLER"),
            "ccn": _text(row, "CCN - BUYER"),
            "npi": _text(row, "NPI - BUYER"),
            "has_more_npis": _flag(row, "MULTIPLE NPI FLAG - BUYER"),
            "seller_ccn": _text(row, "CCN - SELLER"),
            "seller_npi": _text(row, "NPI - SELLER"),
            "seller_has_more_npis": _flag(row, "MULTIPLE NPI FLAG - SELLER"),
            "facility_kind": _facility_kind(row, " - SELLER"),
            "buyer_facility_kind": _facility_kind(row, " - BUYER"),
            "buyer_enrollment_id": buyer_id,
            "buyer_enrollment_state": _text(row, "ENROLLMENT STATE - BUYER"),
            "buyer_pac_id": _text(row, "ASSOCIATE ID - BUYER"),
            "buyer_still_enrolled": place is not None,
            "seller_enrollment_id": seller_id or None,
            "seller_enrollment_state": _text(row, "ENROLLMENT STATE - SELLER"),
            "seller_pac_id": _text(row, "ASSOCIATE ID - SELLER"),
            "record_url": url,
        }
        if sides:
            owners, npis = sides
            facts |= {
                "other_npis": _npis(npis, buyer_id),
                "seller_other_npis": _npis(npis, seller_id),
                "buyer_owners": _side_owners(owners.get(buyer_id, [])),
                "seller_owners": _side_owners(owners.get(seller_id, [])),
            }
        identifiers = {
            "ccn": facts["ccn"],
            "npi": facts["npi"],
            "cms_enrollment_id": buyer_id,
            "seller_cms_enrollment_id": seller_id,
        }
        return facts, Event(
            id=f"{self.provider_id}:change:{buyer_id}:{seller_id}:{day}",
            provider=self.provider_id,
            title=name,
            name=name,
            start_at=datetime.combine(started, datetime.min.time(), UTC) if started else None,
            location=address or state,
            organizer=buyer,
            identifiers={key: str(value) for key, value in identifiers.items() if value},
            url=url,
            attributes=facts,
        )

    # service_parties.search

    async def _service_parties(self, options: ServicePartySearch) -> AdapterResult:
        table = _OWNERS["nursing_home"]
        places, (parties, files) = await asyncio.gather(
            self._places("nursing_home"), self._parties()
        )
        terms = _terms(options.party) if options.party else []
        person_terms = _terms(options.party, _person_runs) if options.party else []
        facility = _terms(options.facility) if options.facility else []
        chain = _terms(options.chain) if options.chain else []
        state = options.state.upper() if options.state else None
        one = options.enrollment_id.upper() if options.enrollment_id else None
        codes = options.codes()

        def named(party: _Party) -> bool:
            if party.person:
                name = _Name.of(party.name, runs=_person_runs)
                return all(term.whole(name) for term in person_terms)
            names = map(_Name.of, (party.name or party.other_name, party.trade_name))
            return any(all(term.starts(name) for term in terms) for name in names)

        def fits(enrollment: str, party: _Party) -> bool:
            place = places.get(enrollment)
            return (
                bool(party.services)
                and one in (None, enrollment)
                and (not codes or any(code in codes for code, *_ in party.services))
                and options.party_type in (None, party.kind)
                and (state is None or (place is not None and place.state == state))
                and (not facility or (place is not None and place.matches(facility)))
                and all(place is not None and term.starts(place.chain) for term in chain)
                and (not terms or named(party))
            )

        def order(key: tuple[str, str]) -> tuple[object, ...]:
            place, name = places.get(key[0]), parties[key].shown
            return (place is None, place.name if place else "", key[0], not name, name or "", key)

        found = await asyncio.to_thread(
            lambda: sorted(
                (key for key, party in parties.items() if fits(key[0], party)), key=order
            )
        )
        chosen = found[options.offset : options.offset + options.limit]
        needed = (*_OWNER_COLUMNS, *_NURSING_ORG_TYPES)
        filed: dict[tuple[str, str], list[dict[str, str]]] = {key: [] for key in chosen}
        for row in await self._of(table, needed, sorted({enrollment for enrollment, _ in chosen})):
            key = row["ENROLLMENT ID"], row["ASSOCIATE ID - OWNER"]
            if key in filed:
                filed[key].append(row)
        built = [
            self._service_party(
                key, parties[key], places.get(key[0]), sorted(rows, key=_stake_order)
            )
            for key, rows in filed.items()
        ]
        note = f"{_PARTY_NOTE} Only nursing homes report this, and many leave it blank."
        if options.party_type:
            note += " CMS published some parties without a name. party_type leaves those out."
        if not found:
            note = "No published party fits this search. Drop a filter or change the words. " + note
        return self._result(
            "parties",
            [facts for facts, _ in built],
            [item for _, item in built],
            len(found),
            options.offset,
            files[0].released,
            note,
            (table, _ENROLLMENTS["nursing_home"]),
            {
                "enrollment_count": len({enrollment for enrollment, _ in found}),
                "party_pac_id_count": len({pac_id for _, pac_id in found}),
            },
            files,
        )

    def _service_party(
        self,
        key: tuple[str, str],
        party: _Party,
        place: _Facility | None,
        rows: list[dict[str, str]],
    ) -> tuple[JsonValue, Primitive]:
        enrollment, pac_id = key
        borrowed = {_ORG_NAMES[0]: party.other_name} if party.other_name and not party.name else {}
        known = _owner_facts(rows[0] | borrowed) if rows else {}
        name = party.shown
        label = known.get("owner_note") if name else _NAMELESS
        notes = [str(label).replace("This owner", "This party")] if label else []
        if borrowed:
            notes.append("CMS left this name blank here and gave it in its list of party owners.")
        facility = place.name if place else None
        url = _OWNERS["nursing_home"].record(enrollment=enrollment, owner=pac_id)
        roles = [text for row in rows if (text := _text(row, "ROLE TEXT - OWNER"))]
        # CMS gives a title or an address with some roles of a party and not with others.
        given = [text for row in rows if (text := _text(row, "TITLE - OWNER"))]
        titles = list(dict.fromkeys(given))
        addresses = [text for row in rows if (text := _address(row, " - OWNER"))]
        facts: dict[str, JsonValue] = {
            "facility": facility,
            "facility_legal_name": _text(place.row, "ORGANIZATION NAME") if place else None,
            "facility_address": _address(place.row) if place else None,
            "facility_state": place.state if place else None,
            "chain": _text(place.row, "AFFILIATION ENTITY NAME") if place else None,
            "ccn": _text(place.row, "CCN") if place else None,
            "npi": _text(place.row, "NPI") if place else None,
            "enrollment_id": enrollment,
            "party": name,
            "party_note": " ".join(notes) or None,
            "party_type": known.get("owner_type", party.kind),
            "party_trade_name": party.trade_name,
            "party_middle_name": _text(rows[0], "MIDDLE NAME - OWNER") if rows else None,
            "party_titles": list(titles),
            "party_address": next(iter(addresses), None),
            "organization_types": known.get("organization_types", []),
            "private_equity": known.get("private_equity"),
            "reit": known.get("reit"),
            "roles": list(roles),
            **party.details(),
            "pac_id": pac_id,
            "record_url": url,
        }
        shown = name or f"Name not published (PAC ID {pac_id})"
        texts = [text for _, text, _ in party.services if text]
        common = {
            "id": f"{self.provider_id}:service:{enrollment}:{pac_id}",
            "provider": self.provider_id,
            "title": shown,
            "summary": f"{', '.join(texts)} for {facility or enrollment}",
            "name": shown,
            "identifiers": {"cms_enrollment_id": enrollment, "pac_id": pac_id},
            "url": url,
            "attributes": facts,
        }
        if facts["party_type"] == "person":
            affiliations = [facility] if facility else []
            return facts, Person.model_validate(
                {**common, "roles": roles + titles, "affiliations": affiliations}
            )
        return facts, Organization.model_validate(
            {**common, "headquarters": facts["party_address"]}
        )

    # facilities.search

    async def _facilities(self, options: FacilitySearch) -> AdapterResult:
        table = _ENROLLMENTS[options.facility_type]
        places, released = await asyncio.gather(
            self._places(options.facility_type), self._released(table)
        )
        npis: _Rows | None = None
        addresses: _Rows | None = None
        files: list[_File] = []
        unread = []
        if options.include_details:
            prefix = _FILE_PREFIX[options.facility_type]
            reading = self._extra(table, f"{prefix}_Additional_NPIs", _NPI_COLUMNS)
            # A search by NPI needs this file. Otherwise it only adds to the rows.
            if read := await (reading if options.npi else if_read(reading)):
                npis = read[0]
                files.append(read[1])
            else:
                unread.append("NPIs")
            if options.facility_type != "nursing_home":
                read = await if_read(
                    self._extra(table, f"{prefix}_Additional_Addresses", _PLACE_COLUMNS)
                )
                if read:
                    addresses = read[0]
                    files.append(read[1])
                else:
                    unread.append("addresses")
        terms = _terms(options.query) if options.query else []
        chain = _terms(options.chain) if options.chain else []
        city = "".join(_words(options.city)) if options.city else None
        state = options.state.upper() if options.state else None
        ccn = options.ccn.upper() if options.ccn else ""

        def fits(place: _Facility) -> bool:
            return (
                (state is None or place.state == state)
                and (city is None or place.city == city != "")
                and (not ccn or place.row["CCN"].startswith(ccn))
                and options.npi
                in (None, place.row["NPI"], *_npis(npis or {}, place.row["ENROLLMENT ID"]))
                and (not terms or place.matches(terms))
                and all(term.starts(place.chain) for term in chain)
            )

        found = await asyncio.to_thread(
            lambda: sorted(
                (place for place in places.values() if fits(place)),
                key=lambda place: (place.name, place.row["ENROLLMENT ID"]),
            )
        )
        chosen = found[options.offset : options.offset + options.limit]
        extras = (npis, addresses) if options.include_details else None
        built = [self._facility(place, table, extras) for place in chosen]
        note = (
            "Lists facilities with a current Medicare enrollment. One hospital can have several "
            "rows, one for each certified unit. Pass enrollment_id to owners.search to see its "
            "owners and officers. CMS keeps extra NPIs and extra addresses of some facilities in "
            "separate files."
        )
        if not options.include_details:
            note += " Set include_details to read them."
        elif options.facility_type == "nursing_home":
            note += " It publishes no file of extra addresses for nursing homes."
        if unread:
            note += f" The file of extra {' and '.join(unread)} could not be read just now."
        if options.facility_type == "nursing_home":
            note += " CMS assigns chain names by its own study of shared owners and managers."
        if not found:
            hint = (
                "This looked at the main NPI of each enrollment only. Set include_details to look "
                "at the extra NPIs too. "
                if options.npi and not options.include_details
                else "Drop a filter or change the words. "
            )
            note = "No current enrollment fits this search. " + hint + note
        return self._result(
            "facilities",
            [facts for facts, _ in built],
            [item for _, item in built],
            len(found),
            options.offset,
            released,
            note,
            (table,),
            files=files,
        )

    def _facility(
        self, place: _Facility, table: _Table, extras: tuple[_Rows | None, _Rows | None] | None
    ) -> tuple[JsonValue, Primitive]:
        row = place.row
        enrollment = row["ENROLLMENT ID"]
        address = _address(row)
        url = table.record(enrollment=enrollment)
        # Clinic, hospice and home health tables spell this column with an underscore.
        profit = row.get("PROPRIETARY NONPROFIT", row.get("PROPRIETARY_NONPROFIT", ""))
        services: list[JsonValue] = [
            column.removeprefix("SUBGROUP - ").lower()
            for column, value in row.items()
            if column.startswith("SUBGROUP - ") and value == "Y" and column != "SUBGROUP - OTHER"
        ]
        if other := _text(row, "SUBGROUP - OTHER TEXT"):
            services.append(other)
        facts: dict[str, JsonValue] = {
            "name": place.name,
            "legal_name": _text(row, "ORGANIZATION NAME"),
            "trade_name": _text(row, "DOING BUSINESS AS NAME"),
            "facility_kind": _facility_kind(row),
            "address": address,
            "city": _text(row, "CITY"),
            "state": place.state,
            "phone": _text(row, "TELEPHONE NUMBER"),
            "ccn": _text(row, "CCN"),
            "npi": _text(row, "NPI"),
            "has_more_npis": _flag(row, "MULTIPLE NPI FLAG"),
            "enrollment_id": enrollment,
            "enrollment_state": _text(row, "ENROLLMENT STATE"),
            "pac_id": _text(row, "ASSOCIATE ID"),
            "chain": _text(row, "AFFILIATION ENTITY NAME"),
            "chain_id": _text(row, "AFFILIATION ENTITY ID"),
            "organization_type": _text(row, "ORGANIZATION TYPE STRUCTURE"),
            "organization_type_text": _text(row, "ORGANIZATION OTHER TYPE TEXT"),
            "profit_status": {"P": "for profit", "N": "nonprofit"}.get(profit),
            "profit_code": profit or None,
            "incorporated": _day(row, "INCORPORATION DATE"),
            "incorporated_in": _text(row, "INCORPORATION STATE"),
            "location_type": _text(row, "PRACTICE LOCATION TYPE"),
            "location_type_text": _text(row, "LOCATION OTHER TYPE TEXT"),
            "hospital_types": services,
            "became_rural_emergency_hospital": _flag(row, "REH CONVERSION FLAG"),
            "converted_on": _day(row, "REH CONVERSION DATE"),
            "former_ccns": _text(row, "CAH OR HOSPITAL CCN"),
            "record_url": url,
        }
        if extras:
            npis, addresses = extras
            facts["other_npis"] = None if npis is None else _npis(npis, enrollment)
            facts["other_addresses"] = (
                None if addresses is None else [_site(r) for r in addresses.get(enrollment, [])]
            )
        identifiers = {
            "cms_enrollment_id": enrollment,
            "pac_id": facts["pac_id"],
            "ccn": facts["ccn"],
            "npi": facts["npi"],
        }
        return facts, Organization(
            id=f"{self.provider_id}:{enrollment}",
            provider=self.provider_id,
            title=place.name,
            name=place.name,
            legal_name=_text(row, "ORGANIZATION NAME"),
            location=address,
            jurisdiction=_text(row, "INCORPORATION STATE"),
            industry=_facility_kind(row),
            identifiers={key: str(value) for key, value in identifiers.items() if value},
            url=url,
            attributes=facts,
        )


def _site(row: dict[str, str]) -> JsonValue:
    return {
        "address": _address(row),
        "city": _text(row, "CITY"),
        "state": _text(row, "STATE"),
        "phone": _text(row, "TELEPHONE NUMBER"),
        "location_type": _text(row, "PRACTICE LOCATION TYPE"),
        "location_type_text": _text(row, "LOCATION OTHER TYPE TEXT"),
    }


def _facility_kind(row: dict[str, str], suffix: str = "") -> str | None:
    kind = _text(row, f"PROVIDER TYPE TEXT{suffix}")
    return kind.removeprefix("PART A PROVIDER - ").lower() if kind else None


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CmsOwnershipAdapter(settings, http)]
