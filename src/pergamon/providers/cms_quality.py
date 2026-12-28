"""US health care facilities, clinicians and group practices with their sizes, from Medicare files.

The Centers for Medicare & Medicaid Services (CMS) publishes these tables on data.cms.gov: the
Provider of Services files, Medicare Physician & Other Practitioners by Provider, the Group
Practice Reassignment list, Medicare enrollments and Nursing Home Chain Performance Measures.

The CMS data service ignores a filter, column or sort it does not understand and shortens a page
that is too big, all without an error. Each read here checks what came back. Star ratings of
one facility are in federal_registers.py.
"""

from __future__ import annotations

import asyncio
import csv
import difflib
import io
import json
import re
from array import array
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from importlib.resources import files
from itertools import islice, pairwise, product
from typing import Annotated, Any, Literal
from urllib.parse import urlencode, urlsplit

from pydantic import BaseModel, BeforeValidator, Field, JsonValue, model_validator

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_unread
from pergamon.primitives import Organization, Person, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file
from pergamon.providers.cms_owners import (
    _cells,
    _fold,
    _Name,
    _person_runs,
    _sent_names,
    _Term,
    _terms,
    _text,
    _Where,
    _words,
)
from pergamon.providers.health_records import practice_system, resolve_system
from pergamon.providers.utils import as_list, as_object, if_read, optional_int

HOST = "data.cms.gov"
_API = f"https://{HOST}/data-api/v1"
_CACHE_SECONDS = 86_400
_TIMEOUT_SECONDS = 60.0
_PAGE_ROWS = 5_000
# Room for one column name and its value in a reply.
_CELL_BYTES = 60
_MAX_NAME_ROWS = 60_000
# More IDs than this make an address the service refuses.
_IDS_PER_REQUEST = 75
_MAX_FILE_BYTES = 100_000_000
_MAX_LOCATIONS = 25
_MAX_CITY_SPELLINGS = 40

Row = dict[str, str]
Json = dict[str, JsonValue]

FacilityType = Literal[
    "hospital",
    "nursing_home",
    "home_health_agency",
    "hospice",
    "dialysis",
    "surgery_center",
    "rural_health_clinic",
    "community_health_center",
    "outpatient_therapy",
    "outpatient_rehabilitation",
    "intellectual_disability_facility",
    "youth_psychiatric_facility",
    "community_mental_health_center",
    "portable_xray",
    "organ_procurement",
]
Setting = Literal["office", "urgent_care", "hospital", "nursing_home", "home", "dialysis", "mixed"]
HospitalType = Literal[
    "short_term",
    "critical_access",
    "long_term_care",
    "psychiatric",
    "rehabilitation",
    "childrens",
    "rural_emergency",
    "religious_nonmedical",
    "transplant_program",
    "not_in_medicare",
]


@dataclass(frozen=True, slots=True)
class _Table:
    """A CMS table. The ID is the one CMS keeps pointed at its newest release."""

    uuid: str
    page: str

    @property
    def rows(self) -> str:
        return f"{_API}/dataset/{self.uuid}/data"

    @property
    def label(self) -> str:
        return self.page.rsplit("/", 1)[-1]

    def record(self, column: str, value: str) -> str:
        """A link that opens the published rows behind one record."""
        return f"{self.rows}?{urlencode({f'filter[{column}]': value})}"


_SITE = f"https://{HOST}"
_FACILITIES = f"{_SITE}/provider-characteristics/hospitals-and-other-facilities"
_ENROLLMENT = f"{_SITE}/provider-characteristics/medicare-provider-supplier-enrollment"
_HOSPITALS = _Table(
    "8ba0f9b4-9493-4aa0-9f82-44ea9468d1b5",
    f"{_FACILITIES}/provider-of-services-file-quality-improvement-and-evaluation-system",
)
_OTHERS = _Table(
    "086e48c4-87a6-4be1-8823-29e8da8f225b",
    f"{_FACILITIES}/provider-of-services-file-internet-quality-improvement-and-evaluation-system",
)
_VOLUME = _Table(
    "8889d81e-2ee7-448f-8713-f071038289b5",
    f"{_SITE}/provider-summary-by-type-of-service/medicare-physician-other-practitioners/"
    "medicare-physician-other-practitioners-by-provider",
)
_GROUPS = _Table(
    "e1f1fa9a-d6b4-417e-948a-c72dead8a41c",
    f"{_ENROLLMENT}/revalidation-clinic-group-practice-reassignment",
)
_ENROLLED = _Table(
    "2457ea29-fc82-48b0-86ec-3b0755de7515",
    f"{_ENROLLMENT}/medicare-fee-for-service-public-provider-enrollment",
)
_SERVICES = _Table(
    "92396110-2aed-4d63-a6a2-5d6207d46a29",
    f"{_SITE}/provider-summary-by-type-of-service/medicare-physician-other-practitioners/"
    "medicare-physician-other-practitioners-by-provider-and-service",
)
_CHAINS = _Table(
    "97ecfad1-d3f1-4d42-b774-d74661d830bc",
    f"{_SITE}/quality-of-care/nursing-home-chain-performance-measures",
)

# Column names, code lists and specialty names, taken from the CMS data dictionaries.
_FIELDS: dict[str, Any] = json.loads(
    files("pergamon.data").joinpath("cms_quality_fields.json").read_text("utf-8")
)
_CODES: dict[str, dict[str, JsonValue]] = _FIELDS["codes"]
_BLANK = frozenset({"", "NOT AVAILABLE", "NOT APPLICABLE"})
_NOT_OFFERED = _BLANK | {"0", "4", "NO", "NP", "FALSE"}
_FLAGS: dict[str, JsonValue] = {"Y": True, "YES": True, "N": False, "NO": False}
# Codes for a service that people outside the site give, alone or with its own staff.
_BY_OTHERS = frozenset({"2", "UA"})
_BY_BOTH = frozenset({"3", "COMBO"})
_SIZE_WORDS = {"dialysis": "stations", "surgery_center": "operating_rooms"}


def _state_code(value: object) -> object:
    if not isinstance(value, str):
        return value
    text = " ".join(value.replace(".", "").split())
    return US_STATES.get(text.lower(), text.upper())


State = Annotated[
    str,
    BeforeValidator(_state_code),
    Field(pattern=r"^[A-Z]{2}$", description="State, as two letters or its full name."),
]
_CITY = Field(
    default=None,
    min_length=2,
    max_length=60,
    description="City name, such as St. Louis. A state can follow, as in Washington DC.",
)


def _placed(city: str | None, state: str | None) -> tuple[str | None, str | None]:
    """Take a state off the end of a city, as in WASHINGTON D.C. or Dayton, Ohio."""
    if not city:
        return city, state
    head, comma, tail = city.rpartition(",")
    if not comma:
        head, _, tail = city.rpartition(" ")
    code = str(_state_code(tail))
    # Without a comma a full state name can be part of the city, as in Fort Washington.
    if not head or code not in US_STATES.values() or (not comma and len(tail.strip(".")) > 3):
        return city, state
    return (head.strip(), code) if state in (None, code) else (city, state)


_ZIP = Field(default=None, pattern=r"^\d{5}$", description="Five-digit ZIP code.")
_LIMIT = Field(default=20, ge=1, le=100, description="Rows to return.")
_OFFSET = Field(default=0, ge=0, le=2_000_000, description="Rows to skip, for paging.")
_SPECIALTY_HELP = (
    "Medical specialty in plain words, such as orthopedic surgery, cardiology, dermatology, "
    "primary care, physical therapist or nurse practitioner."
)


class FacilitySearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    facility_type: FacilityType = Field(
        description=(
            "Kind of facility. nursing_home means a skilled nursing facility. surgery_center "
            "means an ambulatory surgery center. community_health_center means a federally "
            "qualified health center."
        )
    )
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the facility name. A place can be added, such as mercy hospital in "
            "Springfield Ohio."
        ),
    )
    chain: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Company that runs several sites, such as DaVita or Genesis Healthcare. Matches the "
            "chain or the site name. For dialysis and nursing_home only."
        ),
    )
    state: State | None = None
    city: str | None = _CITY
    zip: str | None = _ZIP
    ccn: str | None = Field(
        default=None,
        pattern=r"^[0-9A-Za-z]{6,10}$",
        description="CMS Certification Number, also called the Medicare provider number.",
    )
    ownership: Literal["for_profit", "nonprofit", "government"] | None = Field(
        default=None,
        description="Kind of owner. Sites whose published owner type is unclear are left out.",
    )
    hospital_type: HospitalType | None = Field(
        default=None,
        description=(
            "Kind of hospital, for facility_type hospital only. short_term means a general acute "
            "care hospital. not_in_medicare lists old records of federal, Canadian and other "
            "hospitals."
        ),
    )
    service: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "A service the site offers, such as emergency, MRI, orthopedic surgery or home "
            "hemodialysis. A wrong word returns the list for that kind of facility."
        ),
    )
    min_beds: int | None = Field(
        default=None,
        ge=0,
        le=10_000,
        description="Fewest beds. Counts stations for dialysis and rooms for surgery_center.",
    )
    max_beds: int | None = Field(
        default=None, ge=0, le=10_000, description="Most beds, counted the same way."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> FacilitySearch:
        if self.chain and self.facility_type not in ("dialysis", "nursing_home"):
            raise ValueError("chain works with dialysis and nursing_home only. Use query instead")
        self.city, self.state = _placed(self.city, self.state)
        if self.hospital_type and self.facility_type != "hospital":
            raise ValueError("hospital_type works with facility_type hospital only")
        sized = self.min_beds is not None or self.max_beds is not None
        if sized and not _FIELDS["facilities"][self.facility_type]["beds"]:
            raise ValueError(f"CMS publishes no beds for {self.facility_type}")
        if None not in (self.min_beds, self.max_beds) and self.min_beds > self.max_beds:  # type: ignore[operator]
            raise ValueError("min_beds is more than max_beds")
        return self


class ClinicianSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Name of the clinician, such as Jane Smith. Use the legal first name. For kind "
            "organization, the business name."
        ),
    )
    npi: str | None = Field(
        default=None, pattern=r"^\d{10}$", description="10-digit National Provider Identifier."
    )
    specialty: str | None = Field(
        default=None, min_length=2, max_length=80, description=_SPECIALTY_HELP
    )
    state: State | None = None
    city: str | None = _CITY
    zip: str | None = _ZIP
    min_patients: int | None = Field(
        default=None, ge=1, le=10_000_000, description="Fewest Medicare patients in the year."
    )
    min_services: int | None = Field(
        default=None, ge=1, le=1_000_000_000, description="Fewest Medicare services in the year."
    )
    kind: Literal["person", "organization"] | None = Field(
        default=None,
        description=(
            "person for doctors and other clinicians. organization for labs, ambulance firms, "
            "surgery centers and others that bill in their own name. Without it the specialty "
            "decides, and people are searched when it could be either."
        ),
    )
    sort_by: Literal["patients", "services", "paid"] = Field(
        default="patients", description="Largest first by patients, services or Medicare payments."
    )
    include_details: bool = Field(
        default=False,
        description=(
            "Add drug and other service totals, patient ages, sex and race, and the share of "
            "patients with each condition."
        ),
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> ClinicianSearch:
        if not any((self.name, self.npi, self.specialty, self.state, self.city, self.zip)):
            raise ValueError("Give a name, npi, specialty, state, city or zip")
        self.city, self.state = _placed(self.city, self.state)
        return self


class PracticeSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    specialty: str | None = Field(
        default=None, min_length=2, max_length=80, description=_SPECIALTY_HELP
    )
    state: State | None = None
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "City where clinicians of the practice have their own address. Give the state or a "
            "query too."
        ),
    )
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description=(
            "Words in the legal name of the practice, such as Beacon Orthopaedics. A plain "
            "request such as cardiology groups in Houston, Texas works too."
        ),
    )
    npi: str | None = Field(
        default=None,
        pattern=r"^\d{10}$",
        description="NPI of one clinician, to find the practices that bill for that person.",
    )
    pac_id: str | None = Field(
        default=None,
        pattern=r"^\d{8,10}$",
        description="Medicare ID of one practice, from an earlier result.",
    )
    min_clinicians: int | None = Field(
        default=None,
        ge=1,
        le=100_000,
        description=(
            "Fewest clinicians of any kind, nurse practitioners and therapists included. Sizes "
            "count one state when a state is given, and all states otherwise."
        ),
    )
    max_clinicians: int | None = Field(
        default=None, ge=1, le=100_000, description="Most clinicians of any kind."
    )
    min_physicians: int | None = Field(
        default=None,
        ge=1,
        le=100_000,
        description="Fewest physicians (MD or DO). For over 20 doctors, use 21.",
    )
    min_in_specialty: int | None = Field(
        default=None, ge=1, le=100_000, description="Fewest clinicians in the asked specialty."
    )
    min_locations: int | None = Field(
        default=None,
        ge=1,
        le=10_000,
        description=(
            "Fewest places where the practice works. A place is a city with its ZIP code, so two "
            "offices in one ZIP code count as one. Read location_count in the result."
        ),
    )
    record_system: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "Electronic health record system the practice reported, such as Epic, athenahealth, "
            "eClinicalWorks, NextGen or ModMed. Practices that did not report one are left out."
        ),
    )
    setting: Setting | None = Field(
        default=None,
        description=(
            "Where the practice has the largest share of the visits it bills to Medicare. "
            "Groups of hospitalists and nursing home doctors are filed under internal medicine, so "
            "set office for primary care or another office practice. office keeps practices "
            "without figures, with main_setting null. The other values keep only proven ones. "
            "mixed is a practice where no place reaches min_setting_share."
        ),
    )
    min_setting_share: float = Field(
        default=0.5,
        ge=0.2,
        le=1,
        description=(
            "Smallest share of the visits that main_setting needs, such as 0.8 for groups that "
            "work almost only there. Below it main_setting is mixed."
        ),
    )
    include_payments: bool = Field(
        default=False,
        description=(
            "Add what Original Medicare paid for the clinicians of each practice in the year, as "
            "a low and a high figure. Works for one large practice or several small ones."
        ),
    )
    main_specialty_only: bool = Field(
        default=True,
        description=(
            "With a specialty, keep only practices where it is the largest or ties. Primary care "
            "must also be a third of the doctors, podiatrists, optometrists, dentists and "
            "chiropractors included. Set false to add health systems, specialty clinics and mixed "
            "groups that also have such clinicians."
        ),
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> PracticeSearch:
        self.city, self.state = _placed(self.city, self.state)
        if not any((self.state, self.query, self.npi, self.pac_id)):
            raise ValueError("Give a state, or the name, pac_id or a clinician npi of a practice")
        if self.min_in_specialty and not self.specialty:
            raise ValueError("min_in_specialty needs a specialty")
        if (
            self.min_clinicians
            and self.max_clinicians
            and self.min_clinicians > self.max_clinicians
        ):
            raise ValueError("min_clinicians is more than max_clinicians")
        return self


class PracticeClinicians(BaseModel, extra="forbid", str_strip_whitespace=True):
    pac_id: str = Field(
        pattern=r"^\d{8,10}$", description="Medicare ID of the practice, from practices.search."
    )
    state: State | None = None
    specialty: str | None = Field(
        default=None, min_length=2, max_length=80, description=_SPECIALTY_HELP
    )
    limit: int = _LIMIT
    offset: int = _OFFSET


class ChainSearch(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Words in the chain name, such as Ensign Group.",
    )
    min_facilities: int | None = Field(
        default=None, ge=1, le=10_000, description="Fewest nursing homes in the chain."
    )
    min_rating: float | None = Field(
        default=None, ge=1, le=5, description="Lowest average overall star rating, 1 to 5."
    )
    max_rating: float | None = Field(
        default=None, ge=1, le=5, description="Highest average overall star rating, 1 to 5."
    )
    limit: int = _LIMIT
    offset: int = _OFFSET

    @model_validator(mode="after")
    def check(self) -> ChainSearch:
        if self.min_rating and self.max_rating and self.min_rating > self.max_rating:
            raise ValueError("min_rating is more than max_rating")
        return self


# Reading the question

_LONG_FORMS = {
    "CTR": "CENTER",
    "CNTR": "CENTER",
    "MED": "MEDICAL",
    "HOSP": "HOSPITAL",
    "HOSPITALS": "HOSPITAL",
    "CENTERS": "CENTER",
    "CLINICS": "CLINIC",
    "HLTH": "HEALTH",
    "REG": "REGIONAL",
    "REGL": "REGIONAL",
    "MEM": "MEMORIAL",
    "MEML": "MEMORIAL",
    "UNIV": "UNIVERSITY",
    "REHAB": "REHABILITATION",
    "ASSOC": "ASSOCIATES",
    "ASSOCS": "ASSOCIATES",
    "SURG": "SURGERY",
    "GRP": "GROUP",
    "ORTHOPAEDIC": "ORTHOPEDIC",
    "ORTHOPAEDICS": "ORTHOPEDIC",
    "ORTHOPEDICS": "ORTHOPEDIC",
    "PAEDIATRIC": "PEDIATRIC",
    "PAEDIATRICS": "PEDIATRIC",
    "PEDIATRICS": "PEDIATRIC",
}
_LONG_PATTERN = re.compile(rf"\b(?:{'|'.join(_LONG_FORMS)})\b")
_KIND_WORDS = frozenset(
    "A ALL ANY FIND LIST THE OF FOR HOSPITAL HOSPITALS NURSING HOME HOMES SKILLED FACILITY "
    "FACILITIES AGENCY AGENCIES HOSPICE HOSPICES DIALYSIS CENTER CENTERS CLINIC CLINICS SURGERY "
    "SURGICAL AMBULATORY ASC ASCS SNF SNFS HEALTH CARE COMMUNITY RURAL FQHC FQHCS PRACTICE "
    "PRACTICES GROUP GROUPS DOCTOR DOCTORS PHYSICIAN PHYSICIANS CLINICIANS MEDICAL LARGEST "
    "BIGGEST TOP".split()
)
_HONORIFICS = frozenset("DR DOCTOR MR MRS MS".split())
_CREDENTIALS = frozenset(
    "MD DO PHD NP PA RN DDS DMD DPM OD DC JR SR II III FACS FACC MPH MBA MBBS DNP FNP APRN CNP "
    "CRNP CRNA LCSW PSYD PT DPT".split()
)


def _spelled(text: str) -> str:
    return _LONG_PATTERN.sub(lambda found: _LONG_FORMS[found[0]], _fold(text))


def _from_address(text: str) -> tuple[str, bool]:
    """Take the name out of a pasted web address."""
    if not re.fullmatch(r"(?:https?://)?[\w-]+(?:\.[\w-]+)+(?:[/?#]\S*)?", text, re.I):
        return text, False
    host = urlsplit(text if "//" in text else f"//{text}").hostname or text
    labels = host.split(".")
    if (
        len(labels[-1]) < 2
        or not labels[-1].isalpha()
        or (
            "//" not in text and labels[-1].lower() not in {"com", "org", "net", "edu", "gov", "us"}
        )
    ):
        return text, False
    return labels[-2].replace("-", " "), True


@dataclass(frozen=True, slots=True)
class _Ask:
    """One reading of the question, as name words and a place."""

    text: str
    terms: list[_Term]
    state: str | None = None
    city: str | None = None
    loose: bool = False
    placed: bool = True


def _asks(question: str) -> list[_Ask]:
    """Readings of the question, best first. The next one counts only when this one finds nothing.

    "X in Y" is a name and a place before it is a name. Each is also tried without words such as
    hospital. A place has to come last, so University of Michigan Hospital is not a university
    somewhere in Michigan.
    """
    out: list[_Ask] = []
    city = re.fullmatch(r"(NYC|New York City)\s+(.+)", question, re.I)
    if city and set(_words(_spelled(city[2]))) <= _KIND_WORDS:
        question = f"{city[2]} in {city[1]}"
    if found := re.fullmatch(r"(.+?)[\s,]+(?:in|near)\s+(.+)", question, re.I):
        place = _fold(found[2]).replace(",", " ").split()
        state = None
        for size in range(min(3, len(place)), 0, -1):
            tail = " ".join(place[-size:]).replace(".", "")
            code = US_STATES.get(tail.lower()) or (tail if tail in US_STATES.values() else None)
            if code:
                state, place = code, place[:-size]
                break
        terms = _terms(_spelled(found[1]))
        if {term.word for term in terms} <= _KIND_WORDS:
            terms = []
        out.append(_Ask(found[1], terms, state, " ".join(place) or None))
    out.append(_Ask(question, _terms(_spelled(question))))
    return [reading for ask in out for reading in (ask, _loose(ask)) if reading]


def _loose(ask: _Ask) -> _Ask | None:
    kept = [term for term in ask.terms if term.word not in _KIND_WORDS]
    if not kept or len(kept) == len(ask.terms):
        return None
    text = " ".join(term.word for term in kept)
    return _Ask(text, kept, ask.state, ask.city, loose=True, placed=ask.terms[-1] in kept)


_NEW_YORK = ("NEW YORK", "NEW YORK CITY", "NYC")
_CITY_FORMS = {
    form: forms
    for forms in (
        ("ST", "ST.", "SAINT"),
        ("STE", "STE.", "SAINTE"),
        ("FT", "FT.", "FORT"),
        ("MT", "MT.", "MOUNT"),
        ("HTS", "HTS.", "HEIGHTS"),
    )
    for form in forms
}
_DIRECTIONS = {
    form: forms
    for forms in (
        ("N", "N.", "NORTH"),
        ("S", "S.", "SOUTH"),
        ("E", "E.", "EAST"),
        ("W", "W.", "WEST"),
    )
    for form in forms
}


def _city_key(city: str) -> str:
    """The same letters for every way to write a city."""
    words = [_CITY_FORMS.get(word, (word,))[0] for word in _words(city)]
    if words:
        words[0] = _DIRECTIONS.get(words[0], (words[0],))[-1]
    key = "".join(words)
    return "NEWYORK" if key in ("NYC", "NEWYORKCITY") else key


def _city_spellings(city: str, state: str | None = None) -> tuple[str, ...]:
    """Ways a city is written, as in ST LOUIS, ST. LOUIS and SAINT LOUIS.

    CMS compares whole city names, and clinicians type their own.
    """
    text = " ".join(re.sub(r"\.(?=\w)", ". ", _fold(city).replace("\u2019", "'")).split())
    words = re.sub(r"[.\-]", " ", text).split()
    out = {text, f"{text},", *(glue.join(words) for glue in (" ", "-", ""))}
    if _city_key(city) == "NEWYORK":
        out |= {*_NEW_YORK}
    choices = []
    for n, word in enumerate(words):
        forms: tuple[str, ...] = (word,)
        forms = _CITY_FORMS.get(word) or (_DIRECTIONS.get(word) if n == 0 else None) or (word,)
        if "'" in word:
            forms = tuple(word.replace("'", mark) for mark in ("'", "", " ", "' "))
        elif len(words) > 1 and forms == (word,) and re.fullmatch(r"\w{2,}[^S]S", word):
            forms = (word, f"{word[:-1]}'S")
        elif n == 0 and (found := re.fullmatch(r"(MC|LA|DU|DE|O(?=[^AEIOU]))(\w{3,})", word)):
            forms = (word, f"{found[1]} {found[2]}")
        choices.append(forms)
    for spelled in islice(map(" ".join, product(*choices)), _MAX_CITY_SPELLINGS):
        # A single letter may carry an apostrophe, as in O'FALLON and COEUR D'ALENE.
        out |= {re.sub(r"\b([DOL]) (?=\w)", rf"\1{mark}", spelled) for mark in (" ", "'", "' ", "")}
    if state:
        out |= {f"{text} {state}", f"{text}, {state}"}
    return tuple(sorted(out))


def _place_names(city: str, state: str) -> _Name:
    names = {code: name for name, code in US_STATES.items()}
    also = _NEW_YORK if _city_key(city) == "NEWYORK" else ()
    return _Name.of(city, state, names.get(state), *also)


def _score(ask: _Ask, name: str, names: _Name, place: _Name) -> int | None:
    """How well a name fits, 0 for the same name. None means that it does not fit.

    Words at the end can be the place, as in MERCY HOSPITAL OHIO. 5 means that all of them are.
    """
    if not ask.terms:
        return 0
    missing = [n for n, term in enumerate(ask.terms) if not term.starts(names)]
    if missing:
        if not ask.placed or not all(term.whole(place) for term in ask.terms[missing[0] :]):
            return None
        return 5 if len(missing) == len(ask.terms) else 4
    if _words(_spelled(name)) == _words(_spelled(ask.text)):
        return 0
    return 1 if all(term.whole(names) for term in ask.terms) else 3


@dataclass(frozen=True, slots=True)
class _Least:
    """A smallest number, as a filter."""

    column: str
    value: int

    def params(self, key: str) -> dict[str, str | int]:
        base = f"filter[{key}][condition]"
        return {
            f"{base}[path]": self.column,
            f"{base}[operator]": ">=",
            f"{base}[value]": self.value,
        }

    def holds(self, row: Row) -> bool:
        return float(row.get(self.column) or 0) >= self.value


@dataclass(frozen=True, slots=True)
class _Other:
    """Any value but this one, as a filter."""

    column: str
    value: str

    def params(self, key: str) -> dict[str, str | int]:
        base = f"filter[{key}][condition]"
        return {
            f"{base}[path]": self.column,
            f"{base}[operator]": "<>",
            f"{base}[value]": self.value,
        }

    def holds(self, row: Row) -> bool:
        return _fold(row.get(self.column, "")) != self.value


_Filter = _Where | _Least | _Other


def _columns(condition: _Filter) -> list[str]:
    if isinstance(condition, _Least | _Other):
        return [condition.column]
    return [column for column, _ in condition.tests]


def _is(column: str, *values: str) -> _Where:
    return _Where(((column, tuple(_fold(value) for value in values)),))


# Specialties


@dataclass(frozen=True, slots=True)
class _Specialty:
    name: str
    published: tuple[str, ...]
    physician: bool
    # Names that practices typed themselves. Only the group list has them.
    written_in: tuple[str, ...] = ()
    # Only companies bill under it, such as a lab.
    organization: bool = False


def _published_key(text: str) -> str:
    """The same letters for MATERNAL-FETAL MEDICINE and Maternal & Fetal Medicine."""
    return " ".join(w for w in re.findall(r"[A-Z0-9]+", _fold(text)) if w != "AND")


_SPECIALTIES = {
    name: _Specialty(
        name,
        tuple(entry["names"]),
        entry["physician"],
        tuple(entry.get("written_in", ())),
        entry.get("organization", False),
    )
    for name, entry in _FIELDS["specialties"].items()
}
_BY_PUBLISHED = {
    _published_key(text): specialty
    for specialty in _SPECIALTIES.values()
    for text in (*specialty.published, *specialty.written_in)
}
_DROPPED = frozenset(
    "DOCTOR DR PHYSICIAN GROUP PRACTICE SPECIALIST CLINIC OFFICE AND OF THE CERTIFIED LARGEST "
    "BIGGEST TOP".split()
)


def _specialty_key(text: str) -> frozenset[str]:
    out = set()
    for word in _words(_spelled(text)):
        if len(word) > 3 and not word.endswith("SS"):
            word = word.removesuffix("S")
        for ending, plain in (
            ("OLOGIST", "OLOGY"),
            ("SURGEON", "SURGERY"),
            ("SURGICAL", "SURGERY"),
            ("IATRIST", "IATRY"),
            ("METRIST", "METRY"),
        ):
            if word.endswith(ending):
                word = word.removesuffix(ending) + plain
        out.add(word)
    return frozenset(out - _DROPPED)


_SPECIALTY_WORDS: dict[frozenset[str], tuple[_Specialty, ...]] = (
    {
        _specialty_key(text): (specialty,)
        for specialty in _SPECIALTIES.values()
        for text in specialty.written_in
        if len(text) > 4
    }
    | {
        _specialty_key(text): (specialty,)
        for specialty in _SPECIALTIES.values()
        for text in (*specialty.published, specialty.name)
    }
    | {
        _specialty_key(text): tuple(_SPECIALTIES[name] for name in names)
        for text, names in _FIELDS["specialty_words"].items()
    }
)


def _specialties(text: str | None) -> tuple[_Specialty, ...]:
    if text is None:
        return ()
    key = _specialty_key(text)
    if key and (found := _SPECIALTY_WORDS.get(key)):
        return found
    close = [s for s in _SPECIALTIES if key & _specialty_key(s)] if key else []
    close += difflib.get_close_matches(text.title(), _SPECIALTIES, n=5, cutoff=0.6)
    names = list(dict.fromkeys(close))[:8] or list(_SPECIALTIES)
    raise InvalidOptions(f"CMS has no specialty called {text}. Use one of: {'; '.join(names)}")


def _specialty_columns(asked: Sequence[_Specialty], column: str) -> list[_Where]:
    return [_is(column, *(name for s in asked for name in s.published))] if asked else []


# Reading published values


def _known(row: Row, column: str) -> str | None:
    """The published text, or null where CMS wrote that there is none."""
    value = _text(row, column)
    return None if value is None or value.upper() in _BLANK else value


def _number(row: Row, column: str) -> int | float | str | None:
    value = _known(row, column)
    if value is None or not re.fullmatch(r"-?\d*\.?\d+", value):
        return value
    return float(value) if "." in value else int(value)


def _iso(value: str | None) -> str | None:
    text = re.sub(r"^(\d\d)/(\d\d)/(\d{4})$", r"\3\1\2", value or "")
    found = re.fullmatch(r"(\d{4})-?(\d{2})-?(\d{2})", text)
    return "-".join(found.groups()) if found else value


# No US number starts with 0 or 1. The others are typed to fill the box.
_STAND_IN = re.compile(r"[01]|999|\d{3}(?:5551212|1234567|0000000|9999999)|5551234567|(\d)\1{9}")


def _phone(row: Row, column: str, label: str) -> Json:
    """The published phone number, with a label on one such as 000-000-0000 or 999-555-1212."""
    value = _known(row, column)
    if value is None or not re.fullmatch(r"\d{10}", value):
        return {label: value}
    shown: Json = {label: f"{value[:3]}-{value[3:6]}-{value[6:]}"}
    return shown | (
        {f"{label}_label": "Looks like a placeholder"} if _STAND_IN.match(value) else {}
    )


def _fact(row: Row, column: str, label: str) -> JsonValue:
    """One published value, with codes, dates, counts and switches in plain form."""
    value, kind = _known(row, column), column.lower()
    if value is None:
        return None
    if label in _CODES:
        return _CODES[label].get(value, value)
    if kind.endswith("_dt"):
        return _iso(value)
    if kind.endswith("_cnt"):
        return _number(row, column)
    return _FLAGS.get(value.upper(), value) if kind.endswith("_sw") or kind == "isccrc" else value


def _owner_kind(published: str | None, facility: str) -> str | None:
    text = (published or "").upper()
    if not text or "COMBINATION" in text:
        return None
    if re.search(r"\bNON.?\s?PRO|NOT FOR PROFIT|NONPROFIT|CHURCH|RELIGIOUS", text):
        return "nonprofit"
    if re.search(r"FOR.PROFIT|PROPRIETARY|PHYSICIAN|INDIVIDUAL|PARTNERSHIP|LIMITED LIAB", text):
        return "for_profit"
    if re.search(r"GOVERNMENT|\bCITY|COUNTY|\bSTATE\b|FEDERAL|DISTRICT|PUBLIC|LOCAL|TRIBAL", text):
        return "government"
    # Only the nursing home list files its corporations under for profit.
    return "for_profit" if text == "CORPORATION" and facility == "nursing_home" else None


@dataclass(frozen=True, slots=True)
class _Facility:
    data: Json
    name: str
    names: _Name
    place: _Name
    chain: _Name
    city: str
    size: int | None


def _services(row: Row, columns: dict[str, str]) -> Json:
    """What the site offers, and what people from outside do for it."""
    offered: dict[str, set[str]] = {}
    for column, label in columns.items():
        if (value := row[column].strip().upper()) in _NOT_OFFERED:
            continue
        outside = value in _BY_OTHERS or column.endswith(("_cntrctr_sw", "_arngmt_sw"))
        who = {"staff", "contract"} if value in _BY_BOTH else {"contract" if outside else "staff"}
        offered.setdefault(label, set()).update(who)
    out: Json = {"services": list(offered)}
    contract = [label for label, who in offered.items() if who == {"contract"}]
    shared = [label for label, who in offered.items() if len(who) == 2]
    if contract:
        out["services_under_contract"] = [*contract]
    if shared:
        out["services_by_staff_and_contract"] = [*shared]
    return out


def _facility(row: Row, kind: FacilityType) -> _Facility:
    spec = _FIELDS["facilities"][kind]
    hospital = kind == "hospital"
    keys = _HOSPITAL_KEYS if hospital else _OTHER_KEYS
    subtype: Json = {}
    owner = _known(row, keys["owner"])
    if hospital:
        code = row["PRVDR_CTGRY_SBTYP_CD"].strip()
        subtype["hospital_type"] = _CODES["hospital_type"].get(code, code)
        owner = str(_CODES["hospital_control"].get(owner, owner)) if owner else None
    # Two code lists name an accreditor, one for hospitals.
    facts: Json = {
        label.replace("hospital_accreditor", "accredited_by"): _fact(row, column, label)
        for column, label in spec["facts"].items()
    }
    if re.search(r"E\+\d", str(facts["medicaid_number"])):
        facts["medicaid_number_label"] = "Rounded by CMS, so not usable"
    for label, columns in spec["counts"].items():
        counts = {name: _number(row, column) for column, name in columns.items()}
        known = any(count is not None for count in counts.values())
        facts[label] = {name: n for name, n in counts.items() if n} if known else None
    for label, columns in spec["lists"].items():
        facts[label] = [name for column, name in columns.items() if _fact(row, column, "") is True]
    for label, columns in spec["numbers"].items():
        facts[label] = [value for column in columns if (value := _known(row, column))]
    sizes = [_number(row, column) for column in spec["beds"]]
    size_names = [_SIZE_WORDS.get(kind, "beds"), "certified_beds"]
    # Some rows of clinics have no name, so say it. A bare number reads as a name.
    name = _known(row, keys["name"]) or f"Name not published (CCN {row[keys['ccn']].strip()})"
    city, state = _known(row, keys["city"]) or "", _known(row, keys["state"]) or ""
    county = _known(row, keys["county_state"]), _known(row, keys["county"])
    chain = str(facts.get("chain") or "")
    data: Json = {
        "ccn": row[keys["ccn"]].strip(),
        "name": name,
        "facility_type": kind,
        **subtype,
        **_phone(row, keys["phone"], "phone"),
        **_phone(row, keys["fax"], "fax"),
        "street": _known(row, keys["street"]),
        "city": city or None,
        "state": state or None,
        "zip": _known(row, keys["zip"]),
        "county_fips": f"{county[0]}{county[1]}" if all(county) else None,
        "ownership": _owner_kind(owner, kind),
        "ownership_published": owner,
        **dict(zip(size_names, sizes, strict=False)),
        **facts,
        **(
            {"staff": {v: _number(row, c) for c, v in spec["staff"].items()}}
            if spec["staff"]
            else {}
        ),
        **(_services(row, spec["services"]) if spec["services"] else {}),
        "url": (_HOSPITALS if hospital else _OTHERS).record(keys["ccn"], row[keys["ccn"]].strip()),
    }
    size = sizes[0] if sizes and isinstance(sizes[0], int) else None
    return _Facility(
        data,
        name,
        _Name.of(_spelled(name)),
        _place_names(city, state),
        _Name.of(_spelled(chain)),
        _city_key(city),
        size,
    )


_HOSPITAL_KEYS = {
    "ccn": "PRVDR_NUM", "name": "FAC_NAME", "street": "ST_ADR", "city": "CITY_NAME",
    "state": "STATE_CD", "zip": "ZIP_CD", "phone": "PHNE_NUM", "fax": "FAX_PHNE_NUM",
    "owner": "GNRL_CNTL_TYPE_CD", "kind": "PRVDR_CTGRY_CD", "ended": "PGM_TRMNTN_CD",
    "county_state": "FIPS_STATE_CD", "county": "FIPS_CNTY_CD",
}  # fmt: skip
_OTHER_KEYS = {
    "ccn": "prvdr_num", "name": "fac_name", "street": "st_adr", "city": "city_name",
    "state": "state_cd", "zip": "zip_cd", "phone": "phne_num", "fax": "fax_phne_num",
    "owner": "control_type", "kind": "prvdr_type_id", "ended": "pgm_trmntn_cd",
    "county_state": "fips_state_cd", "county": "fips_cnty_cd",
}  # fmt: skip


# Group practices

_GROUP_COLUMNS = (
    "Group PAC ID",
    "Group Enrollment ID",
    "Group Legal Business Name",
    "Group State Code",
    "Group Reassignments and Physician Assistants",
    "Individual NPI",
    "Individual Specialty Description",
    "Group Due Date",
)
_MEMBER_COLUMNS = (
    *_GROUP_COLUMNS,
    "Individual First Name",
    "Individual Last Name",
    "Individual State Code",
    "Individual Total Employer Associations",
    "Individual Enrollment ID",
    "Individual Due Date",
    "Record Type",
)


def _specialty_name(published: str) -> str:
    known = _BY_PUBLISHED.get(_published_key(published))
    return known.name if known else " ".join(published.split()) or "Not given"


def _due(row: Row, column: str) -> str | None:
    """The day to renew the Medicare enrollment. CMS writes TBD until it sets one."""
    value = _known(row, column)
    return None if value == "TBD" else _iso(value)


@dataclass(frozen=True, slots=True)
class _Reach:
    """A practice in all of its states, with each clinician counted once."""

    clinicians: int
    physicians: int
    states: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Practice:
    """One group practice in one state. Clinicians are counted once each, by their NPI."""

    pac_id: str
    state: str
    name: str
    names: _Name
    enrollments: tuple[str, ...]
    mixes: Counter[tuple[str, ...]]
    due: tuple[str, ...]
    # NPIs, to count a person in several states once.
    people: array[int]
    doctors: array[int]
    # For each of the people, the place of their specialties in mixes.
    jobs: array[int]
    # Known only when the rows of every state were read.
    reach: _Reach | None = None

    @property
    def clinicians(self) -> int:
        return len(self.people)

    @property
    def physicians(self) -> int:
        return len(self.doctors)

    def counted(self, names: frozenset[str]) -> int:
        return sum(n for mix, n in self.mixes.items() if not names.isdisjoint(mix))

    def people_in(self, names: frozenset[str]) -> list[int]:
        kinds = [not names.isdisjoint(mix) for mix in self.mixes]
        return [npi for npi, job in zip(self.people, self.jobs, strict=True) if kinds[job]]

    def by_specialty(self) -> list[tuple[str, int]]:
        counts: Counter[str] = Counter()
        for mix, n in self.mixes.items():
            for name in mix:
                counts[name] += n
        return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


_PHYSICIAN_NAMES = frozenset(s.name for s in _SPECIALTIES.values() if s.physician)


def _ranked(practice: _Practice) -> list[tuple[str, int]]:
    """The specialties that can name a practice. Doctors come first when they are a tenth of it.

    One doctor who signs for 300 therapists does not make a therapy company a doctor's practice.
    """
    ranked = practice.by_specialty()
    if 10 * practice.physicians < practice.clinicians:
        return ranked
    return [(name, n) for name, n in ranked if name in _PHYSICIAN_NAMES]


# No MD or DO, but they run clinics of their own. A foot or vein clinic with a few family doctors
# is no primary care practice.
_CLINIC_OWNERS = frozenset(("Podiatry", "Optometry", "Chiropractic", "Dentist"))
_PRIMARY_CARE = frozenset(s.name for s in _specialties("primary care"))
# Specialties that one word names together, such as the five of cardiology.
_OTHER_FAMILIES = frozenset(
    family
    for found in _SPECIALTY_WORDS.values()
    if len(family := frozenset(s.name for s in found)) > 1
    and family <= (_PHYSICIAN_NAMES | _CLINIC_OWNERS) - _PRIMARY_CARE
)


def _is_main(practice: _Practice, asked: Sequence[_Specialty]) -> bool:
    """Is the asked specialty at least as large as any other? Doctors are compared with doctors.

    Four specialties count together as primary care, so they lead in many heart or eye clinics
    where no single other specialty is larger. They must also be a third of the doctors.
    """
    names = frozenset(s.name for s in asked)
    doctors = any(s.physician for s in asked)
    rivals = _ranked(practice) if doctors else practice.by_specialty()
    if names == _PRIMARY_CARE:
        rivals += [pair for pair in practice.by_specialty() if pair[0] in _CLINIC_OWNERS]
        own = practice.counted(names)
        if 3 * own < practice.counted(_PHYSICIAN_NAMES | _CLINIC_OWNERS):
            return False
        if any(practice.counted(family) > own for family in _OTHER_FAMILIES):
            return False
    return practice.counted(names) >= max((n for name, n in rivals if name not in names), default=0)


def _largest(ranked: list[tuple[str, int]], asked: frozenset[str]) -> str | None:
    """The largest specialty. The asked one wins a tie."""
    return max(ranked, key=lambda item: (item[1], item[0] in asked))[0] if ranked else None


def _practices(rows: list[Row]) -> list[_Practice]:
    """Add up the rows, and check each enrollment against the size that CMS prints on its rows."""
    seen = Counter(row["Group Enrollment ID"] for row in rows)
    people: dict[tuple[str, str], dict[str, set[str]]] = {}
    heads: dict[tuple[str, str], dict[str, str]] = {}
    due: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        enrollment = row["Group Enrollment ID"]
        if row["Group Reassignments and Physician Assistants"] != str(seen[enrollment]):
            raise UpstreamError(
                f"CMS says that enrollment {enrollment} has "
                f"{row['Group Reassignments and Physician Assistants']} members but returned "
                f"{seen[enrollment]}. The list may be changing. Try again tomorrow"
            )
        key = row["Group PAC ID"].zfill(10), row["Group State Code"]
        members = people.setdefault(key, {})
        members.setdefault(row["Individual NPI"], set()).add(
            _specialty_name(row["Individual Specialty Description"])
        )
        heads.setdefault(key, {})[enrollment] = " ".join(row["Group Legal Business Name"].split())
        if day := _due(row, "Group Due Date"):
            due.setdefault(key, set()).add(day)
    out = []
    for (pac_id, state), members in people.items():
        head = heads[pac_id, state]
        name = Counter(head.values()).most_common(1)[0][0]
        held = [tuple(sorted(mix)) for mix in members.values()]
        mixes = Counter(held)
        places = {mix: place for place, mix in enumerate(mixes)}
        names = _Name.of(*{_spelled(text) for text in head.values()})
        doctors = (npi for npi, mix in members.items() if not _PHYSICIAN_NAMES.isdisjoint(mix))
        out.append(
            _Practice(
                pac_id,
                state,
                name,
                names,
                tuple(sorted(head)),
                mixes,
                tuple(sorted(due.get((pac_id, state), ()))),
                array("q", map(int, members)),
                array("q", map(int, doctors)),
                array("I", (places[mix] for mix in held)),
            )
        )
    return out


def _reaches(practices: Iterable[_Practice]) -> dict[str, _Reach]:
    found: dict[str, tuple[set[int], set[int], set[str]]] = {}
    for practice in practices:
        people, doctors, states = found.setdefault(practice.pac_id, (set(), set(), set()))
        people.update(practice.people)
        doctors.update(practice.doctors)
        states.add(practice.state)
    return {
        pac_id: _Reach(len(people), len(doctors), tuple(sorted(states)))
        for pac_id, (people, doctors, states) in found.items()
    }


# Where the visits of a practice take place

# Codes of visits by the place they are for. 99221 is a day in a hospital, 99213 one in an office.
_VISITS = {
    str(code): place
    for place, codes in (
        ("office", (*range(99202, 99206), *range(99211, 99216), *range(92002, 92015))),
        ("office", (*range(90791, 90793), *range(90832, 90839))),
        ("hospital", (*range(99221, 99224), *range(99231, 99237), 99238, 99239, 99291, 99292)),
        ("hospital", (*range(99281, 99286), 90935, 90937, 90945, 90947)),
        ("nursing_home", (*range(99304, 99311), 99315, 99316)),
        ("home", (*range(99341, 99346), *range(99347, 99351))),
        ("dialysis", tuple(range(90951, 90971))),
    )
    for code in codes
}
_NEW_VISITS = frozenset(map(str, range(99202, 99206)))
_OFFICE_VISITS = _NEW_VISITS | frozenset(map(str, range(99211, 99216)))
_WELLNESS = frozenset(("G0402", "G0438", "G0439"))
# Enough people to tell where a practice works, in one request.
_VISITS_SAMPLE = _IDS_PER_REQUEST
_MAX_VISIT_PEOPLE = 9_000
_URGENT_NAME = re.compile(
    r"\b(?:URGENT|IMMEDIATE|EXPRESS|CONVENIENT|WALK[ -]?IN) (?:CARE|CLINIC|MEDICAL|MEDICINE)\b"
)
_FAMILY_NAME = re.compile(r"\b(?:PRIMARY CARE|FAMILY|INTERNAL MEDICINE)\b")
_URGENT_LEAST_VISITS = 500


def _setting(
    name: str, asked: Sequence[int], visits: dict[int, Counter[str]], least: float = 0.5
) -> Json:
    """The place with the largest share of the visits, with the numbers behind it.

    It needs the share ``least``. One doctor with many office visits does not make a company of
    hospital doctors an office, so office also needs most of the clinicians.
    An urgent care clinic bills office visits too. There one visit in five is a new patient and
    yearly wellness visits are rare. In primary care they are one in twenty and one in six.
    """
    own = [
        (Counter({_VISITS[code]: 0 for code in seen if code in _VISITS}), seen)
        for npi in asked
        if (seen := visits.get(npi))
    ]
    total: Counter[str] = Counter()
    codes: Counter[str] = Counter()
    mainly: Counter[str] = Counter()
    for places, seen in own:
        for code, n in seen.items():
            if place := _VISITS.get(code):
                places[place] += n
        if places:
            mainly[max(places, key=lambda place: (places[place], place))] += 1
        total.update(places)
        codes.update(seen)
    every = total.total()
    office = sum(codes[code] for code in _OFFICE_VISITS)
    new = sum(codes[code] for code in _NEW_VISITS) / office if office else None
    wellness = sum(codes[code] for code in _WELLNESS) / office if office else None
    main = max(total, key=lambda place: (total[place], mainly[place])) if every else None
    if main and (
        total[main] < least * every
        or (main == "office" and mainly["office"] < max(mainly.values()))
    ):
        main = "mixed"
    walk_in = (
        office >= _URGENT_LEAST_VISITS
        and new is not None
        and wellness is not None
        and new >= 0.18
        and wellness < 0.1
    )
    urgent = _URGENT_NAME.search(_fold(name)) and not _FAMILY_NAME.search(_fold(name))
    if urgent or (main == "office" and walk_in):
        main = "urgent_care"
    return {
        "main_setting": main,
        "clinicians_read": len(asked),
        "clinicians_with_visits": mainly.total(),
        "clinicians_by_main_setting": dict(mainly.most_common()),
        "visit_shares": {place: round(n / every, 2) for place, n in total.most_common()}
        if every
        else {},
        "new_patient_share_of_office_visits": None if new is None else round(new, 2),
        "yearly_checkups_per_office_visit": None if wellness is None else round(wellness, 2),
    }


_Rows = dict[str, tuple[tuple[str, ...], ...]]


def _whole_practices(rows: list[Row]) -> list[_Practice]:
    """Practices from rows of every state, so that each knows its full size."""
    practices = _practices(rows)
    reaches = _reaches(practices)
    return [replace(practice, reach=reaches[practice.pac_id]) for practice in practices]


def _pac_forms(pac_id: str) -> tuple[str, str]:
    """CMS drops the leading zeros of this ID in its answers."""
    return pac_id.lstrip("0"), pac_id.zfill(10)


def _by_enrollment(content: bytes, columns: Sequence[str]) -> _Rows:
    """Rows of a file that CMS lists beside the enrollments. Only those of groups are kept."""
    reader = csv.reader(io.TextIOWrapper(io.BytesIO(content), "utf-8-sig", "replace", newline=""))
    head = next(reader, [])
    if missing := [name for name in ("ENRLMT_ID", *columns) if name not in head]:
        raise UpstreamError(f"CMS changed an enrollment file. Missing: {missing}")
    key, places = head.index("ENRLMT_ID"), [head.index(name) for name in columns]
    out: _Rows = {}
    # Equal rows share one object, because there are a million of them.
    same: dict[tuple[Any, ...], tuple[Any, ...]] = {}
    for cells in reader:
        if len(cells) != len(head):
            raise UpstreamError("CMS returned a damaged enrollment file")
        if cells[key].startswith("O"):
            value = tuple(cells[place].strip() for place in places)
            have = out.get(cells[key], ())
            if value not in have:
                rows = (*have, same.setdefault(value, value))
                out[cells[key]] = same.setdefault(rows, rows)
    if not out:
        raise UpstreamError("CMS returned an empty enrollment file")
    return out


# Clinicians

_VOLUME_FIELDS: dict[str, dict[str, str]] = _FIELDS["volume"]
_VOLUME_HEAD = (
    "Rndrng_NPI",
    "Rndrng_Prvdr_Last_Org_Name",
    "Rndrng_Prvdr_First_Name",
    "Rndrng_Prvdr_MI",
    "Rndrng_Prvdr_Crdntls",
    "Rndrng_Prvdr_Ent_Cd",
    "Rndrng_Prvdr_St1",
    "Rndrng_Prvdr_St2",
    "Rndrng_Prvdr_City",
    "Rndrng_Prvdr_State_Abrvtn",
    "Rndrng_Prvdr_Zip5",
    "Rndrng_Prvdr_Cntry",
    "Rndrng_Prvdr_RUCA",
    "Rndrng_Prvdr_RUCA_Desc",
    "Rndrng_Prvdr_Type",
    "Rndrng_Prvdr_Mdcr_Prtcptg_Ind",
    *_VOLUME_FIELDS["totals"],
)
_HIDDEN = {"drug_services": "Drug_Sprsn_Ind", "other_services": "Med_Sprsn_Ind"}
_VOLUME_ALL = (
    *_VOLUME_HEAD,
    *_HIDDEN.values(),
    *(c for part in _VOLUME_FIELDS.values() for c in part),
)
_SORTS = {"patients": "Tot_Benes", "services": "Tot_Srvcs", "paid": "Tot_Mdcr_Pymt_Amt"}
_HOME_LABEL = "Address from the NPI registry. It can be a home."


def _person_name(row: Row, *columns: str) -> str:
    return " ".join(part for column in columns if (part := _text(row, column)))


def _clinician(row: Row, details: bool) -> Json:
    person = row["Rndrng_Prvdr_Ent_Cd"] == "I"
    street = [_text(row, "Rndrng_Prvdr_St1"), _text(row, "Rndrng_Prvdr_St2")]
    out: Json = {
        "npi": row["Rndrng_NPI"],
        "name": _person_name(
            row, "Rndrng_Prvdr_First_Name", "Rndrng_Prvdr_MI", "Rndrng_Prvdr_Last_Org_Name"
        ),
        "credentials": _text(row, "Rndrng_Prvdr_Crdntls"),
        "kind": "person" if person else "organization",
        "specialty": _text(row, "Rndrng_Prvdr_Type"),
        "street": ", ".join(part for part in street if part) or None,
        "city": _text(row, "Rndrng_Prvdr_City"),
        "state": _text(row, "Rndrng_Prvdr_State_Abrvtn"),
        "zip": _text(row, "Rndrng_Prvdr_Zip5"),
        "country": _text(row, "Rndrng_Prvdr_Cntry"),
        **({"address_label": _HOME_LABEL} if person else {}),
        "area": _text(row, "Rndrng_Prvdr_RUCA_Desc"),
        "ruca_code": _text(row, "Rndrng_Prvdr_RUCA"),
        "accepts_medicare_rates": {"Y": True, "N": False}.get(row["Rndrng_Prvdr_Mdcr_Prtcptg_Ind"]),
        **{label: _number(row, c) for c, label in _VOLUME_FIELDS["totals"].items()},
    }
    if details:
        for part, columns in _VOLUME_FIELDS.items():
            if part != "totals":
                out[part] = {label: _number(row, c) for c, label in columns.items()}
        for part, column in _HIDDEN.items():
            if mark := _text(row, column):
                out[f"{part}_hidden"] = {
                    "*": "Fewer than 11 patients",
                    "#": "Hidden so that the other part cannot be worked out",
                }.get(mark, mark)
    return out | {"url": _VOLUME.record("Rndrng_NPI", row["Rndrng_NPI"])}


@dataclass(frozen=True, slots=True)
class _PersonName:
    """One reading of a typed name, as first, middle and last."""

    words: list[str]
    # Both parts of a surname such as SMITH-JONES. A middle initial never stands for one.
    joined: frozenset[str]
    titles: list[str]


def _person_names(text: str) -> list[_PersonName]:
    """Readings of a typed name, best first. DO can be a surname or a degree."""
    text = re.sub(r"\bPH\.?\s?D\b\.?", "PHD", _fold(text))
    parts = [part for part in text.split(",") if _words(part)] or [text]
    after: list[str] = []
    while len(parts) > 1 and set(tail := _words(parts[-1])) <= _CREDENTIALS:
        after += tail
        parts.pop()
    surname = _words(parts[0]) if len(parts) > 1 else []
    out: list[_PersonName] = []
    for degree in (False, True):
        words, titles = _words(" ".join(parts[1:] or parts)), [*after]
        while len(words) > 1 and words[0] in _HONORIFICS:
            titles.append(words.pop(0))
        while (left := len(words) + len(surname) - 1) and words[-1:] and words[-1] in _CREDENTIALS:
            if words[-1] == "DO" and not (degree and left > 1):
                break
            titles.append(words.pop())
        words += surname
        hyphened = [_words(token) for token in parts[0].split() if "-" in token]
        joined = frozenset(w for token in hyphened if token[-1:] == words[-1:] for w in token)
        if not out or out[0].words != words:
            out.append(_PersonName(words, joined, titles))
    return out


def _person_fit(asked: _PersonName, terms: Sequence[_Term]) -> Callable[[Row], int | None]:
    """0 when every word is in the name, 1 when a middle initial or a joined word stands for one."""
    loose = {*asked.words[1:-1]} - asked.joined

    def fit(row: Row) -> int | None:
        middle = _fold(row["Rndrng_Prvdr_MI"]).strip(" .")
        name = _Name.of_person(
            row["Rndrng_Prvdr_First_Name"], middle, row["Rndrng_Prvdr_Last_Org_Name"]
        )
        missing = [term.word for term in terms if not term.whole(name)]
        # CMS keeps only the first letter of a middle name.
        if missing and not (middle and all(w in loose and w.startswith(middle) for w in missing)):
            return None
        # An Do is also Ando, but An Do comes first.
        return 0 if all(t.word in name.words | name.joined for t in terms) else 1

    return fit


_MAX_PAID_PEOPLE = 1_500
_PAYMENT_NOTE = (
    "medicare_payments adds up what Original Medicare paid for the clinicians of the practice in "
    "one year. No source publishes a total by practice. low_usd counts the people who bill for no "
    "other group. high_usd adds everything paid for people who also bill for other groups. Drugs, "
    "imaging and surgery center fees billed under a company number, Medicare Advantage, Medicaid "
    "and private insurance are missing, so this is not the revenue of the practice."
)
_MEDICARE_ONLY = (
    "Counts cover Original Medicare only. Medicare Advantage, Medicaid and private insurance are "
    "left out, so real totals are higher."
)


def _snake(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


class CmsQualityAdapter(SourceAdapter):
    provider_id = "cms-provider-metrics"

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._http = http
        self._settings = settings
        self._page_rows = _PAGE_ROWS
        self._memory = Memory()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {capability.id for capability in self.descriptor.capabilities}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="CMS Facility, Clinician and Practice Size",
            description=(
                "Find US hospitals, nursing homes, dialysis centers, surgery centers and other "
                "health facilities with phone, beds, staff and services, clinicians with their "
                "Medicare volume, and medical practices by specialty and number of doctors."
            ),
            homepage=_GROUPS.page,
            license="U.S. Government work (https://www.usa.gov/government-works)",
            attribution="Centers for Medicare & Medicaid Services (CMS)",
            capabilities=(
                CapabilityDescriptor(
                    id="facilities.search",
                    summary=(
                        "Find hospitals, nursing homes, dialysis centers, surgery centers, "
                        "hospices and clinics by place, bed count, owner type or service, with "
                        "phone, address and staff counts."
                    ),
                    input_model=FacilitySearch,
                ),
                CapabilityDescriptor(
                    id="clinicians.search",
                    summary=(
                        "Find doctors, nurse practitioners and therapists by name, specialty or "
                        "city, with Medicare patients, services and payments for the year."
                    ),
                    input_model=ClinicianSearch,
                ),
                CapabilityDescriptor(
                    id="practices.search",
                    summary=(
                        "List medical group practices in a state or city by specialty, number of "
                        "doctors and health record system (EHR), such as orthopedic groups in Ohio "
                        "with over 20 doctors. Can add yearly Medicare payments."
                    ),
                    input_model=PracticeSearch,
                ),
                CapabilityDescriptor(
                    id="practice_clinicians.list",
                    summary=(
                        "List the doctors and other clinicians who bill through one medical group "
                        "practice, with specialty and Medicare patients."
                    ),
                    input_model=PracticeClinicians,
                ),
                CapabilityDescriptor(
                    id="nursing_home_chains.search",
                    summary=(
                        "Compare nursing home chains by number of homes, average star rating, "
                        "staffing, fines and payment denials."
                    ),
                    input_model=ChainSearch,
                ),
            ),
        )

    # Reading CMS tables

    async def _get(self, url: str, params: dict[str, str | int]) -> HttpResult:
        result = await self._http.get(
            url, params=params, allowed_hosts=(HOST,), timeout_seconds=_TIMEOUT_SECONDS
        )
        ensure_success(result, provider=self.provider_id)
        return result

    async def _count(self, table: _Table, filters: dict[str, str | int]) -> int:
        """Rows that pass the filters. CMS counts every row when it ignores a filter."""
        reply = as_object((await self._get(f"{table.rows}/stats", filters)).json())
        found, total = optional_int(reply.get("found_rows")), optional_int(reply.get("total_rows"))
        if found is None or total is None:
            raise UpstreamError("CMS did not return found_rows and total_rows")
        if total == 0:
            raise UpstreamError(f"CMS returned an empty {table.label} table")
        if filters and found == total:
            raise UpstreamError(
                f"CMS ignored the filter on its {table.label} table. A column may have changed"
            )
        return found

    async def _page(
        self,
        table: _Table,
        needed: Sequence[str],
        where: Sequence[_Filter],
        extra: dict[str, str | int],
    ) -> list[Row]:
        needed = list(dict.fromkeys((*needed, *(c for w in where for c in _columns(w)))))
        params = _params(where) | {"column": ",".join(needed)} | extra
        result = await self._get(table.rows, params)

        def parse() -> list[Row]:
            rows = [_cells(as_object(row)) for row in as_list(result.json())]
            if rows and (missing := [column for column in needed if column not in rows[0]]):
                raise UpstreamError(f"CMS changed its {table.label} table. Missing: {missing}")
            if not all(condition.holds(row) for row in rows for condition in where):
                raise UpstreamError(
                    f"CMS returned rows from {table.label} that do not fit the filter"
                )
            return rows

        return await asyncio.to_thread(parse)

    async def _pull(
        self,
        table: _Table,
        needed: Sequence[str],
        where: Sequence[_Filter],
        *,
        max_rows: int | None = None,
        advice: str = "",
    ) -> list[Row]:
        """Read every row that passes the filters."""
        found = await self._count(table, _params(where))
        fits = self._settings.max_response_bytes // (_CELL_BYTES * len(needed))
        size = max(1, min(self._page_rows, fits))
        if max_rows is not None and found > max_rows:
            raise InvalidOptions(f"These words fit {found:,} rows, which is too many. {advice}")
        pages = await asyncio.gather(
            *(
                self._page(table, needed, where, {"size": size, "offset": offset})
                for offset in range(0, found, size)
            )
        )
        rows = [row for page in pages for row in page]
        if len(rows) != found:
            raise UpstreamError(
                f"CMS counted {found:,} rows in {table.label} but returned {len(rows):,}. Try again"
            )
        return rows

    async def _by_ids(
        self,
        table: _Table,
        needed: Sequence[str],
        column: str,
        ids: Iterable[str],
        *where: _Filter,
    ) -> list[Row]:
        """The rows of many IDs. One ID in two requests would return its rows twice."""
        single = list(dict.fromkeys(ids))
        chunks = [single[n : n + _IDS_PER_REQUEST] for n in range(0, len(single), _IDS_PER_REQUEST)]
        parts = await asyncio.gather(
            *(self._pull(table, needed, [_is(column, *chunk), *where]) for chunk in chunks)
        )
        return [row for part in parts for row in part]

    async def _by_pac_ids(
        self, needed: Sequence[str], pac_ids: Iterable[str], *where: _Filter
    ) -> list[Row]:
        """The rows of many practices.

        CMS answers to an ID with and without its leading zeros. So both forms go in one request,
        or the practice comes back twice and looks twice its size.
        """
        single = list(dict.fromkeys(pac_id.zfill(10) for pac_id in pac_ids))
        size = _IDS_PER_REQUEST // 2
        parts = await asyncio.gather(
            *(
                self._pull(
                    _GROUPS,
                    needed,
                    [
                        _is(
                            "Group PAC ID",
                            *(form for one in single[n : n + size] for form in _pac_forms(one)),
                        ),
                        *where,
                    ],
                )
                for n in range(0, len(single), size)
            )
        )
        return [row for part in parts for row in part]

    async def _enrollment_file(self, name: str, columns: Sequence[str]) -> _Rows:
        """One of the files that CMS lists beside the enrollments."""

        async def build() -> _Rows:
            reply = await self._get(f"{_API}/dataset-resources/{_ENROLLED.uuid}", {})
            for file in map(as_object, as_list(as_object(reply.json()).get("data"))):
                if str(file.get("name") or "").startswith(f"{name} Sub-File"):
                    found = await read_file(
                        self._http,
                        self._settings,
                        provider=self.provider_id,
                        url=str(file.get("downloadURL")),
                        allowed_hosts=(HOST,),
                        max_bytes=_MAX_FILE_BYTES,
                        whole=True,  # CMS ignores a request for a part.
                    )
                    rows = await asyncio.to_thread(_by_enrollment, found.content, columns)
                    del found
                    free_memory()
                    return rows
            raise UpstreamError(f"CMS no longer lists its {name} Sub-File")

        return await self._memory.remember(f"enrollment file:{name}", build)

    async def _released(self, table: _Table) -> Json:
        """Name and period of the release in use, from the file list CMS keeps per table."""

        async def build() -> Json:
            reply = await self._get(f"{_API}/dataset-resources/{table.uuid}", {})
            for file in as_list(as_object(reply.json()).get("data")):
                name = str(as_object(file).get("name") or "")
                if found := re.search(r"(?:Q[1-4] |[A-Z][a-z]{2} )?20\d\d$", name):
                    return {"file": name, "period": found[0]}
            return {"file": None, "period": None}

        # The rows are still good without a date, and the note says that it is missing.
        released = await if_read(self._memory.remember(f"released:{table.uuid}", build))
        return released or {"file": None, "period": None}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "facilities.search" and isinstance(options, FacilitySearch):
            return await self._facilities(options)
        if capability_id == "clinicians.search" and isinstance(options, ClinicianSearch):
            return await self._clinicians(options)
        if capability_id == "practices.search" and isinstance(options, PracticeSearch):
            return await self._groups(options)
        if capability_id == "practice_clinicians.list" and isinstance(options, PracticeClinicians):
            return await self._members(options)
        if capability_id == "nursing_home_chains.search" and isinstance(options, ChainSearch):
            return await self._chains(options)
        raise UpstreamError(f"{self.provider_id} has no {capability_id}")

    def _result(
        self,
        key: str,
        rows: list[Json],
        items: list[Primitive],
        total: int,
        offset: int,
        released: Json,
        note: str,
        tables: Sequence[_Table],
        **extra: JsonValue,
    ) -> AdapterResult:
        end = offset + len(rows)
        if total and not rows:
            note = f"There are {total:,} rows, so offset {offset:,} is past the end. {note}"
        if released["period"] is None:
            note += " CMS did not give the period of this file for this read."
        listed: list[JsonValue] = [*rows]
        return AdapterResult(
            data={
                key: listed,
                "count": len(rows),
                "total": total,
                **extra,
                **released,
                "note": note,
            },
            primitives=items,
            source_urls=[url for table in tables for url in (table.page, table.rows)],
            page=Page(total=total, next_cursor=str(end) if rows and end < total else None),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    # facilities.search

    async def _directory(self, kind: FacilityType) -> list[_Facility]:
        async def build() -> list[_Facility]:
            spec = _FIELDS["facilities"][kind]
            hospital = kind == "hospital"
            keys = _HOSPITAL_KEYS if hospital else _OTHER_KEYS
            needed = [
                *keys.values(),
                *(["PRVDR_CTGRY_SBTYP_CD"] if hospital else []),
                *spec["beds"],
                *(column for part in ("facts", "staff", "services") for column in spec[part]),
                *(
                    c
                    for part in ("counts", "lists", "numbers")
                    for v in spec[part].values()
                    for c in v
                ),
            ]
            where = [_is(keys["kind"], spec["type_id"]), _is(keys["ended"], "00")]
            rows = await self._pull(_HOSPITALS if hospital else _OTHERS, needed, where)
            if not rows:
                raise UpstreamError(f"CMS returned no open {kind} rows")
            return await asyncio.to_thread(lambda: [_facility(row, kind) for row in rows])

        return await self._memory.remember(f"facilities:{kind}", build)

    async def _facilities(self, options: FacilitySearch) -> AdapterResult:
        kind = options.facility_type
        table = _HOSPITALS if kind == "hospital" else _OTHERS
        services = _asked_services(kind, options.service) if options.service else None
        places, released = await asyncio.gather(self._directory(kind), self._released(table))
        return await asyncio.to_thread(
            self._facility_result, options, services, places, released, table
        )

    def _facility_result(
        self,
        options: FacilitySearch,
        services: set[str] | None,
        places: list[_Facility],
        released: Json,
        table: _Table,
    ) -> AdapterResult:
        kind = options.facility_type
        query, from_url = _from_address(options.query) if options.query else (None, False)
        kept = [place for place in places if _facility_fits(options, services, place)]
        found: list[tuple[int, _Facility]] = []
        for ask in _asks(query) if query else [_Ask("", [])]:
            city = _city_key(ask.city) if ask.city else None
            found = []
            for place in kept:
                if ask.state not in (None, place.data["state"]) or city not in (None, place.city):
                    continue
                score = _score(ask, place.name, place.names, place.place)
                if score in (None, 5) and all(term.starts(place.chain) for term in ask.terms):
                    score = 4
                if score is not None:
                    found.append((score, place))
            if found:
                break
        extra: dict[str, JsonValue] = {}
        note = (
            "These are old CMS records of hospitals outside Medicare. Most date from 1991 and the "
            "hospital may have closed. State CN means Canada."
            if options.hospital_type == "not_in_medicare"
            else "This is the CMS list of open sites that Medicare or Medicaid certifies."
        )
        note += (
            " Beds, staff and services are what the site reported at its last survey, which can be "
            "years ago, so 0 staff can mean not reported. A false in_compliance_at_last_survey is "
            "common and is not a rating. The list has no star ratings, fines or websites."
        )
        if kind == "community_health_center":
            note += (
                " Each row is one site and not one organization, and the list does not say which "
                "sites belong together. For organizations with all their sites, patients, doctors "
                "and grants use hrsa-health-centers organizations.search."
            )
        if kind == "hospital":
            note += (
                " For beds available to patients in a named year use cms-hospitals "
                "hospitals.search. The two can differ widely, because a hospital can be certified "
                "for many more beds than it runs."
            )
        if _FIELDS["facilities"][kind]["staff"]:
            note += " Staff counts are full-time equivalents, not people."
        if options.ownership:
            unclear = sum(place.data["ownership"] is None for _, place in found)
            found = [pair for pair in found if pair[1].data["ownership"] == options.ownership]
            extra["unclear_ownership"] = unclear
            if unclear:
                note += (
                    f" Sites that also fit but publish no clear owner type: {unclear:,}. They are "
                    "not shown."
                )
        if options.chain:
            note += " Each site types its own chain name, so some sites of a chain can be missing."
            terms = _terms(_spelled(options.chain))
            by_name = sum(not all(t.starts(place.chain) for t in terms) for _, place in found)
            if by_name:
                note += (
                    f" Sites with these words only in their own name: {by_name:,}. Check that they "
                    "belong to the chain."
                )
        if services and any("nocturnal" in service for service in services):
            note += (
                " CMS marks night dialysis only where it was new at the survey, so this is not a "
                "full list."
            )
        if kind == "hospital" and not options.hospital_type and not options.ccn:
            others = Counter(
                str(place.data["hospital_type"])
                for _, place in found
                if place.data["hospital_type"] in ("transplant_program", "not_in_medicare")
            )
            found = [pair for pair in found if pair[1].data["hospital_type"] not in others]
            extra["left_out"] = dict(others)
            if others:
                note += (
                    f" Rows left out here: {others.total():,}. They are transplant programs inside "
                    "listed hospitals, or military, veterans and other hospitals outside Medicare. "
                    "Set hospital_type to see them."
                )
        sized = options.min_beds is not None or options.max_beds is not None
        if query and ask.loose and found:
            note += (
                " No name had every word, so words such as hospital were left out of the search."
            )
        found.sort(
            key=lambda pair: (
                pair[0],
                -(pair[1].size or 0) if sized or kind == "hospital" else 0,
                pair[1].name,
                str(pair[1].data["ccn"]),
            )
        )
        if from_url:
            note += " The name was read from a web address. Check that it is the same company."
        if found and all(score == 5 for score, _ in found):
            note += " No name fits these words. The rows are sites in a place with that name."
        if not found:
            note = (
                "No open site fits this search. Try fewer words, the older or legal name, or "
                f"another facility_type. {note}"
            )
        chosen = [place for _, place in found[options.offset : options.offset + options.limit]]
        units = ("psychiatric_unit_ended_on", "rehabilitation_unit_ended_on")
        if any(place.data.get(unit) for place in chosen for unit in units):
            note += (
                " A psychiatric or rehabilitation unit with an ended_on date is no longer a "
                "separate unit, so its beds are an old figure."
            )
        items: list[Primitive] = [
            Organization(
                id=f"cms-facility:{place.data['ccn']}",
                provider=self.provider_id,
                title=place.name,
                name=place.name,
                industry=kind,
                location=_line(place.data),
                url=str(place.data["url"]),
                identifiers={"ccn": str(place.data["ccn"])},
                attributes={
                    k: place.data[k]
                    for k in ("phone", "phone_label", "ownership", *_sizes(place.data))
                    if k in place.data
                },
            )
            for place in chosen
        ]
        rows = [place.data for place in chosen]
        return self._result(
            "facilities", rows, items, len(found), options.offset, released, note, [table], **extra
        )

    # clinicians.search

    async def _clinicians(self, options: ClinicianSearch) -> AdapterResult:
        for ask in _asks(options.name) if options.name and not options.specialty else []:
            if (ask.state or ask.city) and _specialty_key(ask.text) in _SPECIALTY_WORDS:
                # "Cardiologist in Cleveland" is a specialty and a place, not a name.
                place = {"state": options.state or ask.state, "city": options.city or ask.city}
                options = options.model_copy(update={"specialty": ask.text, "name": None, **place})
                break
        asked = _specialties(options.specialty)
        if asked and not any(s.published for s in asked):
            raise InvalidOptions(
                f"The yearly file has no {asked[0].name}. CMS files these people under a broader "
                "specialty or as Undefined Physician Type. practices.search knows this specialty"
            )
        companies = [s.name for s in asked if s.organization]
        kind = options.kind or (
            "organization" if asked and len(companies) == len(asked) else "person"
        )
        where: list[_Filter] = []
        if options.kind or not options.npi:
            where.append(_is("Rndrng_Prvdr_Ent_Cd", "I" if kind == "person" else "O"))
        where += _specialty_columns(asked, "Rndrng_Prvdr_Type")
        if options.npi:
            where.append(_is("Rndrng_NPI", options.npi))
        if options.state:
            where.append(_is("Rndrng_Prvdr_State_Abrvtn", options.state))
        if options.city:
            where.append(_is("Rndrng_Prvdr_City", *_city_spellings(options.city, options.state)))
        if options.zip:
            where.append(_is("Rndrng_Prvdr_Zip5", options.zip))
        if options.min_patients:
            where.append(_Least("Tot_Benes", options.min_patients))
        if options.min_services:
            where.append(_Least("Tot_Srvcs", options.min_services))
        sort = _SORTS[options.sort_by]
        needed = _VOLUME_ALL if options.include_details else _VOLUME_HEAD
        released_task = asyncio.create_task(self._released(_VOLUME))
        try:
            if options.name:
                rows, total, about_name = await self._named(options, kind, where, sort, needed)
            else:
                about_name = ""
                page: dict[str, str | int] = {
                    "size": options.limit,
                    "offset": options.offset,
                    "sort": f"-{sort},Rndrng_NPI",
                }
                total, rows = await asyncio.gather(
                    self._count(_VOLUME, _params(where)), self._page(_VOLUME, needed, where, page)
                )
                if len(rows) != max(0, min(options.limit, total - options.offset)):
                    raise UpstreamError(
                        f"CMS counted {total:,} clinicians but returned {len(rows)} at offset "
                        f"{options.offset:,}. Try again"
                    )
                sizes = [float(row[sort] or 0) for row in rows]
                if any(a < b for a, b in pairwise(sizes)):
                    raise UpstreamError(f"CMS ignored the sort on {sort}")
            practices = await if_read(self._practices_of([row["Rndrng_NPI"] for row in rows]))
            released = await released_task
        finally:
            released_task.cancel()
        out = []
        items: list[Primitive] = []
        for row in rows:
            data = _clinician(row, options.include_details)
            data["practices"] = None if practices is None else practices.get(row["Rndrng_NPI"], [])
            out.append(data)
            items.append(self._clinician_item(data))
        note = (
            f"{_MEDICARE_ONLY} Clinicians with 10 or fewer such patients in the year are missing. "
            "practices lists the groups that bill for the person now, by Medicare enrollment. "
            f"The file has no phone. Look the NPI up in the NPI registry for one.{about_name}"
        )
        if practices is None:
            note += " The groups could not be read, so practices is empty here."
        if options.include_details:
            note += (
                " In patients_with_condition_percent, 75 means 75 or more. Null means hidden "
                "because fewer than 11 patients are in the group."
            )
        if companies and kind == "person":
            note += f" Set kind to organization to find {' and '.join(companies)}."
        if not total:
            note = (
                "No clinician in this file fits the search. Try the legal first name, fewer "
                "filters or another specialty word. Set kind to organization for a lab, a "
                f"surgery center or another company. {note}"
                if kind == "person"
                else "No organization in this file fits the search. Try the legal name or fewer "
                f"filters. Set kind to person for a doctor or another clinician. {note}"
            )
        year = released["period"]
        return self._result(
            "clinicians",
            out,
            items,
            total,
            options.offset,
            released,
            note,
            [_VOLUME, _GROUPS],
            year=int(str(year)[-4:]) if year else None,
            specialties_searched=[s.name for s in asked],
            kind_searched=kind if options.kind or not options.npi else None,
        )

    async def _named(
        self,
        options: ClinicianSearch,
        kind: str,
        where: list[_Filter],
        sort: str,
        needed: Sequence[str],
    ) -> tuple[list[Row], int, str]:
        """Find a name in two steps. CMS narrows it by letters, then whole words decide here."""
        columns = _VOLUME_HEAD[:9]
        advice = "Add a first and last name, a state, a city or a specialty"
        found: list[tuple[int, Row]] = []
        note = ""
        for ask in _asks(str(options.name)):
            place: list[_Filter] = []
            if ask.state:
                place.append(_is("Rndrng_Prvdr_State_Abrvtn", ask.state))
            if ask.city:
                place.append(_is("Rndrng_Prvdr_City", *_city_spellings(ask.city, ask.state)))
            if kind == "person":
                if ask.loose:
                    continue
                readings = _person_names(ask.text)
            else:
                readings = [_PersonName([], frozenset(), [])]
            for reading in readings:
                if kind == "person":
                    terms = _terms(" ".join(reading.words), _person_runs)
                    fit = _person_fit(reading, terms)
                    ends = {reading.words[0], reading.words[-1]}
                    sent = _sent_names([t for t in terms if t.word in ends], _VOLUME_HEAD[1:3])
                else:
                    fit = _business_fit(ask.terms)
                    sent = _sent_names(_telling(ask.terms), _VOLUME_HEAD[1:2])
                if not sent:
                    raise InvalidOptions(f"The name needs a longer word. {advice}")
                rows = await self._pull(
                    _VOLUME,
                    (*columns, sort),
                    [*where, *place, *sent],
                    max_rows=_MAX_NAME_ROWS,
                    advice=advice,
                )
                found = await asyncio.to_thread(_fitting, rows, fit)
                note = (
                    f" Read as titles and not searched: {', '.join(reading.titles)}."
                    if reading.titles
                    else ""
                )
                if found:
                    break
            if found:
                break
        if loose := sum(score for score, _ in found):
            note += (
                f" For {loose:,} of these only a middle initial or a joined word fits. They come "
                "last and can be other people."
            )
        found.sort(key=lambda pair: (pair[0], -float(pair[1][sort] or 0), pair[1]["Rndrng_NPI"]))
        ids = [
            row["Rndrng_NPI"] for _, row in found[options.offset : options.offset + options.limit]
        ]
        full = {row["Rndrng_NPI"]: row for row in await self._volume(ids, needed)}
        if missing := set(ids) - set(full):
            raise UpstreamError(f"CMS did not return the rows of {sorted(missing)[:3]}. Try again")
        return [full[npi] for npi in ids], len(found), note

    async def _volume(self, npis: Sequence[str], needed: Sequence[str]) -> list[Row]:
        return await self._by_ids(_VOLUME, needed, "Rndrng_NPI", npis)

    async def _practices_of(self, npis: Sequence[str]) -> dict[str, list[JsonValue]]:
        needed = (*_GROUP_COLUMNS[:4], "Individual NPI")
        out: dict[str, dict[tuple[str, str], JsonValue]] = {}
        for row in await self._by_ids(_GROUPS, needed, "Individual NPI", npis):
            key = row["Group PAC ID"].zfill(10), row["Group State Code"]
            out.setdefault(row["Individual NPI"], {})[key] = {
                "name": _text(row, "Group Legal Business Name"),
                "pac_id": key[0],
                "state": key[1],
            }
        return {npi: list(found.values()) for npi, found in out.items()}

    def _clinician_item(self, data: Json) -> Primitive:
        npi, name = str(data["npi"]), str(data["name"])
        shared: dict[str, Any] = {
            "id": f"npi:{npi}",
            "provider": self.provider_id,
            "title": name,
            "name": name,
            "url": str(data["url"]),
            "identifiers": {"npi": npi},
            "attributes": {
                key: data.get(key) for key in ("specialty", "medicare_patients", "services")
            },
        }
        if data.get("kind") == "organization":
            return Organization(**shared, location=_line(data), industry=str(data["specialty"]))
        groups = [str(as_object(group)["name"]) for group in as_list(data.get("practices") or [])]
        return Person(**shared, roles=[str(data["specialty"])], affiliations=groups)

    # practices.search

    async def _state_practices(self, state: str) -> list[_Practice]:
        async def build() -> list[_Practice]:
            rows = await self._pull(_GROUPS, _GROUP_COLUMNS, [_is("Group State Code", state)])
            return await asyncio.to_thread(_practices, rows)

        return await self._memory.remember(f"practices:{state}", build)

    async def _groups(self, options: PracticeSearch) -> AdapterResult:
        asked = _specialties(options.specialty)
        query, from_url = _from_address(options.query) if options.query else (None, False)
        city = options.city
        here: set[int] = set()
        found: list[tuple[int, _Practice]] = []
        for ask in _asks(query) if query else [_Ask("", [])]:
            state = ask.state or options.state
            if ask.state and options.state not in (None, ask.state):
                continue
            if (ask.state or ask.city) and (
                named := _SPECIALTY_WORDS.get(_specialty_key(ask.text))
            ):
                # "Orthopedic groups in Ohio" is a specialty and a state, not a practice name.
                asked, ask = asked or named, _Ask("", [], ask.state, ask.city)
            pool = await self._pool(options, ask.terms, state)
            city = ask.city or options.city
            if city:
                here = await self._people_in(city, state, asked)
                pool = [practice for practice in pool if not here.isdisjoint(practice.people)]
            found = []
            for practice in pool:
                if state in (None, practice.state):
                    place = _place_names("", practice.state)
                    score = _score(ask, practice.name, practice.names, place)
                    if score is not None and score != 5:
                        found.append((score, practice))
            if found:
                break
        names = frozenset(s.name for s in asked)
        fits = [pair for pair in found if _practice_fits(options, names, pair[1], state is None)]
        mixed = [pair for pair in fits if asked and not _is_main(pair[1], asked)]
        if options.main_specialty_only and mixed:
            dropped = {pair[1].pac_id + pair[1].state for pair in mixed}
            fits = [pair for pair in fits if pair[1].pac_id + pair[1].state not in dropped]
        sites = await if_read(self._enrollment_file("Address", ("CITY_NAME", "STATE_CD", "ZIP_CD")))
        if options.min_locations:
            if sites is None:
                raise UpstreamError(
                    "CMS did not return its file of practice locations, so min_locations cannot be "
                    "checked. Leave it out or try later."
                )
            fits = [pair for pair in fits if len(_places(pair[1], sites)) >= options.min_locations]
        system = resolve_system(options.record_system) if options.record_system else None
        if system:
            tested = len(fits)
            fits, unknown = await asyncio.to_thread(_with_system, fits, system)
        settings: dict[tuple[str, ...], Json] = {}
        least = options.min_setting_share
        no_figures = other_setting = 0
        if options.setting:
            settings = await self._settings_of(
                [practice for _, practice in fits], names, asked, least
            )
            kept = []
            for pair in fits:
                main = settings[pair[1].enrollments]["main_setting"]
                no_figures += main is None
                if main == options.setting or (main is None and options.setting == "office"):
                    kept.append(pair)
                elif main is not None:
                    other_setting += 1
            fits = kept
        fits.sort(
            key=lambda pair: (
                pair[0],
                -len(here.intersection(pair[1].people)),
                -pair[1].counted(names) if asked else 0,
                -pair[1].clinicians,
                pair[1].name,
                pair[1].pac_id,
                pair[1].state,
            )
        )
        chosen = [practice for _, practice in fits[options.offset : options.offset + options.limit]]
        ids = [enrollment for practice in chosen for enrollment in practice.enrollments]
        released, enrolled, reaches = await asyncio.gather(
            self._released(_GROUPS),
            self._by_ids(_ENROLLED, ("ENRLMT_ID", "NPI", "MULTIPLE_NPI_FLAG"), "ENRLMT_ID", ids),
            self._everywhere(chosen),
        )
        paid = await if_read(self._payments(chosen)) if options.include_payments else {}
        payments = paid or {}
        if asked and not settings:
            try:
                settings = await self._settings_of(chosen, names, asked, least)
            except InvalidOptions:
                settings = {}  # The note says that they are missing.
            except UpstreamError:
                note_unread()
                settings = {}
        visits_released = await self._released(_SERVICES) if settings else None
        where = bool(asked or options.setting)
        more = await if_read(self._enrollment_file("Additional NPIs", ("NPI",)))
        npis: dict[str, list[Row]] = {}
        for row in enrolled:
            npis.setdefault(row["ENRLMT_ID"], []).append(row)
        rows = [
            _practice_row(practice, names, npis, sites, more, reaches[practice.pac_id])
            | (_where_seen(settings.get(practice.enrollments), visits_released) if where else {})
            | ({"clinicians_in_city": len(here.intersection(practice.people))} if city else {})
            | (
                {"medicare_payments": payments[practice.enrollments]}
                if practice.enrollments in payments
                else {}
            )
            for practice in chosen
        ]
        note = (
            "A practice here is a group that bills Medicare for its clinicians. Each clinician is "
            "counted once in each state by NPI, so do not add up the rows of a pac_id. The "
            "all_states fields count everyone once. People who left may still be listed until the "
            "group tells CMS. Doctors who do not bill Medicare, or bill alone, are missing. One "
            "brand can use several legal names. physicians means MD and DO specialties. "
            "main_specialty looks at doctors first when they are at least 10% of the practice. "
            "CMS gives no phone or street here. Look up a group_npi in the NPI registry for them."
        )
        if paid is None:
            note += " The payments could not be read, so medicare_payments is missing here."
        if any(as_object(row)["record_system"] for row in rows):
            note += (
                " record_system is what one reporting group named, when that group holds at least "
                "a third of the practice. It is for the year shown there."
            )
        if any(as_object(row)["record_system"] is None for row in rows):
            note += (
                " A record_system of null means that the public file does not show it. Try "
                "health-record-systems organizations.search with the name."
            )
        if settings and rows:
            note += f" {_SETTING_NOTE}"
        elif where and rows:
            note += " CMS did not return the visits, so main_setting is missing."
        apart = Counter(
            str(as_object(row)["main_setting"])
            for row in rows
            if as_object(row).get("main_setting") not in (None, "office")
        )
        if apart and not options.setting:
            parts = ", ".join(f"{n:,} {place}" for place, n in apart.most_common())
            note += (
                f" In {apart.total():,} of these {len(rows):,} rows the clinicians do not mainly "
                f"work in an office: {parts}. Set setting to office to leave them out."
            )
        if options.setting:
            note += (
                f" setting left out {other_setting:,} practices that do not mainly work there. "
                f"{no_figures:,} have no visit figures and are "
                f"{'kept' if options.setting == 'office' else 'left out'}."
            )
        if system:
            note += (
                f" Of {tested:,} practices that fit otherwise, {unknown:,} have no known record "
                "system and are left out."
            )
        if payments:
            note += f" {_PAYMENT_NOTE}"
        if city:
            note += (
                " clinicians_in_city counts people whose own address in the yearly billing file "
                "is in the city. A practice with none there is not listed, even with an office."
            )
        if rows and sites is None:
            note += " CMS did not return its file of practice locations."
        elif any(as_object(row)["location_count"] for row in rows):
            note += (
                f" location_count counts cities with their ZIP codes, so two offices in one ZIP "
                f"code are one place. locations shows up to {_MAX_LOCATIONS} of them."
            )
        if rows and more is None:
            note += " CMS did not return its file of other NPIs."
        unclear = sum(n for p in chosen for name, n in p.by_specialty() if name not in _SPECIALTIES)
        if unclear:
            note += f" People with no clear specialty: {unclear:,}. They are not in physicians."
        extra: dict[str, JsonValue] = {"specialties_searched": [*sorted(names)]}
        if asked and mixed:
            biggest = max(mixed, key=lambda pair: pair[1].counted(names))[1]
            extra["mixed_practices"] = len(mixed)
            share = ", or too few for primary care" if names == _PRIMARY_CARE else ""
            note += (
                f" Left out here: {len(mixed):,} that have such clinicians but more of another "
                f"specialty{share}, such as {biggest.name}. Set main_specialty_only to false to "
                "add them."
                if options.main_specialty_only
                else f" In {len(mixed):,} of these another specialty is larger. See main_specialty."
            )
        if any(not specialty.published for specialty in asked):
            note += (
                " Few practices write in this specialty, so most such doctors are listed under a "
                "wider one."
            )
        if len(asked) > 1:
            note += " The specialties in specialties_searched are counted together."
        if len({practice.pac_id for practice in chosen}) < len(chosen):
            note += " A pac_id in several states has one row for each state."
        if from_url:
            note += " The name was read from a web address. Check that it is the same company."
        if not fits:
            note = (
                "No practice fits this search. Try the legal business name, a wider specialty or "
                f"smaller numbers. {note}"
            )
        items: list[Primitive] = [
            Organization(
                id=f"cms-practice:{row['pac_id']}:{row['state']}",
                provider=self.provider_id,
                title=str(row["name"]),
                name=str(row["name"]),
                industry=str(row["main_specialty"]),
                location=str(row["state"]),
                url=str(row["url"]),
                identifiers={"medicare_pac_id": str(row["pac_id"])},
                attributes={
                    k: row.get(k)
                    for k in (
                        "clinicians",
                        "physicians",
                        "clinicians_all_states",
                        "in_asked_specialty",
                        "main_setting",
                        "record_system",
                    )
                },
            )
            for row in rows
        ]
        return self._result(
            "practices",
            rows,
            items,
            len(fits),
            options.offset,
            released,
            note,
            [
                _GROUPS,
                _ENROLLED,
                *([_VOLUME] if city or payments else []),
                *([_SERVICES] if settings else []),
            ],
            **extra,
        )

    async def _settings_of(
        self,
        practices: Sequence[_Practice],
        names: frozenset[str],
        asked: Sequence[_Specialty],
        least: float,
    ) -> dict[tuple[str, ...], Json]:
        """Where each practice sees patients, read from the clinicians in the asked specialty."""
        read: dict[tuple[str, ...], list[int]] = {}
        for practice in practices:
            people = practice.people_in(names) if asked else list(practice.doctors)
            read[practice.enrollments] = (people or list(practice.people))[:_VISITS_SAMPLE]
        everyone = sorted({npi for people in read.values() for npi in people})
        if len(everyone) > _MAX_VISIT_PEOPLE:
            raise InvalidOptions(
                f"setting reads the visits of {_MAX_VISIT_PEOPLE:,} clinicians at most, and these "
                f"practices need {len(everyone):,}. Add a city or raise min_physicians or "
                "min_in_specialty"
            )
        visits: dict[int, Counter[str]] = {}
        needed = ("Rndrng_NPI", "HCPCS_Cd", "Tot_Srvcs")
        for row in await self._by_ids(_SERVICES, needed, "Rndrng_NPI", list(map(str, everyone))):
            if (code := row["HCPCS_Cd"]) in _VISITS or code in _WELLNESS:
                count = visits.setdefault(int(row["Rndrng_NPI"]), Counter())
                count[code] += round(float(row["Tot_Srvcs"]))
        return {
            practice.enrollments: _setting(practice.name, read[practice.enrollments], visits, least)
            for practice in practices
        }

    async def _payments(self, practices: Sequence[_Practice]) -> dict[tuple[str, ...], Json]:
        """What Medicare paid for the clinicians of each practice, split by where they bill."""
        everyone = sorted({npi for practice in practices for npi in practice.people})
        if len(everyone) > _MAX_PAID_PEOPLE:
            raise InvalidOptions(
                f"include_payments reads {_MAX_PAID_PEOPLE:,} clinicians at most, and these "
                f"practices have {len(everyone):,}. Set a smaller limit or max_clinicians"
            )
        ids = [str(npi) for npi in everyone]
        paid_column = _SORTS["paid"]
        yearly, billing, released = await asyncio.gather(
            self._volume(ids, ("Rndrng_NPI", paid_column)),
            self._by_ids(_GROUPS, ("Group PAC ID", "Individual NPI"), "Individual NPI", ids),
            self._released(_VOLUME),
        )
        paid = {int(row["Rndrng_NPI"]): _number(row, paid_column) for row in yearly}
        groups: dict[int, set[str]] = {}
        for row in billing:
            groups.setdefault(int(row["Individual NPI"]), set()).add(row["Group PAC ID"].zfill(10))
        out: dict[tuple[str, ...], Json] = {}
        for practice in practices:
            known = {
                npi: float(amount)
                for npi in practice.people
                if isinstance(amount := paid.get(npi), (int, float))
            }
            alone = {npi for npi in known if len(groups.get(npi, ())) <= 1}
            low, high = sum(known[npi] for npi in alone), sum(known.values())
            out[practice.enrollments] = {
                "year": released["period"],
                "low_usd": round(low, 2),
                "high_usd": round(high, 2),
                "clinicians_who_bill_only_here": len(alone),
                "clinicians_who_also_bill_elsewhere": len(known) - len(alone),
                "clinicians_without_a_figure": practice.clinicians - len(known),
            }
        return out

    async def _people_in(
        self, city: str, state: str | None, asked: Sequence[_Specialty]
    ) -> set[int]:
        """NPIs of clinicians whose own address is in the city."""
        where: list[_Filter] = [
            _is("Rndrng_Prvdr_Ent_Cd", "I"),
            _is("Rndrng_Prvdr_City", *_city_spellings(city, state)),
        ]
        if state:
            where.append(_is("Rndrng_Prvdr_State_Abrvtn", state))
        if any(specialty.published for specialty in asked):
            where += _specialty_columns(asked, "Rndrng_Prvdr_Type")
        return {int(row["Rndrng_NPI"]) for row in await self._pull(_VOLUME, ("Rndrng_NPI",), where)}

    async def _everywhere(self, practices: Sequence[_Practice]) -> dict[str, _Reach]:
        """The size of each practice in all states."""
        needed = ("Group PAC ID", *_GROUP_COLUMNS[1:])
        by_state: dict[str, list[_Practice]] = {}
        out: dict[str, _Reach] = {}
        for practice in practices:
            if practice.reach:
                out[practice.pac_id] = practice.reach
            else:
                by_state.setdefault(practice.state, []).append(practice)
        for state, group in by_state.items():
            ids = [practice.pac_id for practice in group]
            rows = await self._by_pac_ids(needed, ids, _Other("Group State Code", state))
            out |= _reaches([*group, *await asyncio.to_thread(_practices, rows)])
        return out

    async def _pool(
        self, options: PracticeSearch, terms: Sequence[_Term], state: str | None
    ) -> list[_Practice]:
        """Whole practices that could fit, read as narrowly as the question allows."""
        area = [_is("Group State Code", state)] if state else []
        if options.pac_id:
            where = [_is("Group PAC ID", *_pac_forms(options.pac_id))]
            rows = await self._pull(_GROUPS, _GROUP_COLUMNS, where)
            return await asyncio.to_thread(_whole_practices, rows)
        if options.npi:
            mine = await self._pull(
                _GROUPS, _GROUP_COLUMNS, [_is("Individual NPI", options.npi), *area]
            )
            places = {(row["Group PAC ID"].zfill(10), row["Group State Code"]) for row in mine}
            ids = sorted({pac_id for pac_id, _ in places})
            rows = await self._by_pac_ids(_GROUP_COLUMNS, ids)
            whole = await asyncio.to_thread(_whole_practices, rows)
            return [practice for practice in whole if (practice.pac_id, practice.state) in places]
        if terms and (sent := _sent_names(_telling(terms), ("Group Legal Business Name",))):
            rows = await self._pull(
                _GROUPS,
                _GROUP_COLUMNS,
                [*sent, *area],
                max_rows=None if state else _MAX_NAME_ROWS,
                advice="Add a state or a more distinctive word",
            )
            return await asyncio.to_thread(_practices if state else _whole_practices, rows)
        if state:
            return await self._state_practices(state)
        raise InvalidOptions("Add a state or a more distinctive word to the practice name")

    # practice_clinicians.list

    async def _members(self, options: PracticeClinicians) -> AdapterResult:
        asked = _specialties(options.specialty)
        where = [
            _is("Group PAC ID", *_pac_forms(options.pac_id)),
            *([_is("Group State Code", options.state)] if options.state else []),
        ]
        rows, released, volume_released = await asyncio.gather(
            self._pull(_GROUPS, _MEMBER_COLUMNS, where),
            self._released(_GROUPS),
            self._released(_VOLUME),
        )
        practices = await asyncio.to_thread(_practices, rows)
        wanted = {s.name for s in asked}
        members: dict[str, Json] = {}
        kinds: dict[str, set[str]] = {}
        for row in rows:
            npi = row["Individual NPI"]
            kinds.setdefault(npi, set()).add(
                _specialty_name(row["Individual Specialty Description"])
            )
            members.setdefault(
                npi,
                {
                    "npi": npi,
                    "name": _person_name(row, "Individual First Name", "Individual Last Name"),
                    "last_name": _text(row, "Individual Last Name"),
                    "enrollment_state": _text(row, "Individual State Code"),
                    # CMS counts enrollments of groups here, not practices.
                    "group_enrollment_count": _number(
                        row, "Individual Total Employer Associations"
                    ),
                    "enrollment_ids": [],
                    "billing_kinds": [],
                    "medicare_renewal_due": _due(row, "Individual Due Date"),
                },
            )
            for label, column in (
                ("enrollment_ids", "Individual Enrollment ID"),
                ("billing_kinds", "Record Type"),
            ):
                if row[column] not in (kept := as_list(members[npi][label])):
                    kept.append(row[column])
        people = [
            person
            for npi, person in members.items()
            if not wanted or not wanted.isdisjoint(kinds[npi])
        ]
        people.sort(
            key=lambda p: (_fold(str(p["last_name"])), _fold(str(p["name"])), str(p["npi"]))
        )
        chosen = people[options.offset : options.offset + options.limit]
        ids = [str(person["npi"]) for person in chosen]
        yearly, groups = await asyncio.gather(
            if_read(self._volume(ids, _VOLUME_HEAD)), if_read(self._practices_of(ids))
        )
        volume = {row["Rndrng_NPI"]: row for row in yearly or []}
        out: list[Json] = []
        items: list[Primitive] = []
        for person in chosen:
            npi = str(person["npi"])
            billed = _clinician(volume[npi], False) if npi in volume else {}
            specialties = sorted(kinds[npi])
            mine = None if groups is None else groups.get(npi, [])
            data: Json = {
                **{key: value for key, value in person.items() if key != "last_name"},
                "practice_count": None
                if mine is None
                else len({str(as_object(group)["pac_id"]) for group in mine}),
                "practices": mine,
                "specialty": specialties[0],
                "specialties": list(specialties),
                **{key: billed.get(key) for key in _MEMBER_VOLUME},
                **({"address_label": _HOME_LABEL} if billed else {}),
                "url": _GROUPS.record("Individual NPI", npi),
            }
            out.append(data)
            items.append(self._clinician_item(data))
        note = (
            "These clinicians let the practice bill Medicare for them. A person who left may still "
            f"be listed. Patients and payments are for {volume_released['period'] or 'one year'} "
            f"across every practice the person bills for. {_MEDICARE_ONLY} They are empty when "
            "the person had 10 or fewer such patients. The city is the person's own registry "
            "address, not always this practice. practice_count is the number of practices the "
            "person bills for, in all states. For the hospitals where they work, give these NPIs "
            "as npis to cms-hospital-affiliations affiliations.search."
        )
        if yearly is None:
            note += " The patients and payments could not be read, so they are empty here."
        if groups is None:
            note += " The other practices could not be read, so practices is empty here."
        if not rows:
            where_text = " in this state" if options.state else ""
            note = f"CMS has no practice with this pac_id{where_text}. {note}"
        elif not people:
            note = f"The practice has nobody in this specialty. {note}"
        return self._result(
            "clinicians",
            out,
            items,
            len(people),
            options.offset,
            released,
            note,
            [_GROUPS, _VOLUME],
            practices=[
                {"name": p.name, "pac_id": p.pac_id, "state": p.state, "clinicians": p.clinicians}
                for p in practices
            ],
            volume_period=volume_released["period"],
        )

    # nursing_home_chains.search

    async def _chains(self, options: ChainSearch) -> AdapterResult:
        async def build() -> list[Row]:
            total, reply = await asyncio.gather(
                self._count(_CHAINS, {}), self._get(_CHAINS.rows, {"size": self._page_rows})
            )
            rows = [_cells(as_object(row)) for row in as_list(reply.json())]
            missing = [column for column in _CHAIN_COLUMNS if column not in rows[0]] if rows else []
            if missing:
                raise UpstreamError(f"CMS changed its {_CHAINS.label} table. Missing: {missing}")
            if len(rows) != total:
                raise UpstreamError(
                    f"CMS counted {total:,} chains but returned {len(rows):,}. Try again"
                )
            return rows

        rows, released = await asyncio.gather(
            self._memory.remember("chains", build), self._released(_CHAINS)
        )
        terms = _terms(_spelled(options.query)) if options.query else []
        national: Json | None = None
        found: list[Json] = []
        for row in rows:
            data: Json = {_snake(column): _number(row, column) for column in row}
            data["chain"], data["chain_id"] = _text(row, "Chain"), _known(row, "Chain ID")
            if data["chain"] == "National" and not data["chain_id"]:
                national = data
                continue
            rating, homes = data[_snake(_CHAIN_RATING)], data["number_of_facilities"]
            if (options.min_facilities and not _at_least(homes, options.min_facilities)) or (
                options.min_rating and not _at_least(rating, options.min_rating)
            ):
                continue
            if options.max_rating and not (
                isinstance(rating, int | float) and rating <= options.max_rating
            ):
                continue
            name = _Name.of(_spelled(str(data["chain"])))
            if all(term.starts(name) for term in terms):
                data["url"] = _CHAINS.record("Chain ID", str(data["chain_id"]))
                found.append(data)
        found.sort(key=lambda d: (-_float(d["number_of_facilities"]), str(d["chain"])))
        chosen = found[options.offset : options.offset + options.limit]
        items: list[Primitive] = [
            Organization(
                id=f"cms-nursing-home-chain:{data['chain_id']}",
                provider=self.provider_id,
                title=str(data["chain"]),
                name=str(data["chain"]),
                industry="nursing_home",
                url=str(data["url"]),
                identifiers={"cms_chain_id": str(data["chain_id"])},
                attributes={
                    k: data[k]
                    for k in (
                        "number_of_facilities",
                        _snake(_CHAIN_RATING),
                        "total_number_of_fines",
                    )
                },
            )
            for data in chosen
        ]
        note = (
            "CMS groups nursing homes into chains from the owners they report, so a chain name can "
            "differ from the brand. Ratings are averages across the chain, not for one home. To "
            "list the homes, use cms-ownership facilities.search with chain."
        )
        if not found:
            note = f"No chain fits. Homes run alone or in very small groups are not listed. {note}"
        return self._result(
            "chains",
            chosen,
            items,
            len(found),
            options.offset,
            released,
            note,
            [_CHAINS],
            national_average=national,
        )


_CHAIN_RATING = "Average overall 5-star rating"
_CHAIN_COLUMNS = (
    "Chain",
    "Chain ID",
    "Number of facilities",
    _CHAIN_RATING,
    "Total number of fines",
    "Total amount of fines in dollars",
    "Total number of payment denials",
)
_MEMBER_VOLUME = (
    "credentials",
    "street",
    "city",
    "state",
    "zip",
    "medicare_patients",
    "services",
    "medicare_paid_usd",
)


def _params(where: Sequence[_Filter]) -> dict[str, str | int]:
    out: dict[str, str | int] = {}
    for index, condition in enumerate(where):
        out |= condition.params(f"g{index}x")
    return out


def _float(value: JsonValue) -> float:
    return float(value) if isinstance(value, int | float) else 0.0


def _at_least(value: JsonValue, least: float) -> bool:
    return isinstance(value, int | float) and value >= least


def _line(data: Json) -> str | None:
    region = " ".join(str(data[key]) for key in ("state", "zip") if data.get(key))
    parts = (data.get("street"), data.get("city"), region)
    return ", ".join(str(part) for part in parts if part) or None


def _sizes(data: Json) -> list[str]:
    return [key for key in ("beds", *_SIZE_WORDS.values()) if key in data]


def _telling(terms: Sequence[_Term]) -> list[_Term]:
    """Words worth sending to CMS. A state at the end, or a word with a short form, may differ."""
    kept = list(terms)
    states = {word for name in US_STATES for word in _words(name)}
    while len(kept) > 1 and kept[-1].word in states:
        kept.pop()
    shortened = set(_LONG_FORMS.values()) - {"ORTHOPEDIC", "PEDIATRIC"}
    return [term for term in kept if term.word not in shortened] or kept


def _fitting(rows: Iterable[Row], fit: Callable[[Row], int | None]) -> list[tuple[int, Row]]:
    return [(score, row) for row in rows if (score := fit(row)) is not None]


def _business_fit(terms: Sequence[_Term]) -> Callable[[Row], int | None]:
    def fit(row: Row) -> int | None:
        name = _Name.of(_spelled(row["Rndrng_Prvdr_Last_Org_Name"]))
        return 0 if all(term.starts(name) for term in terms) else None

    return fit


def _asked_services(kind: FacilityType, text: str) -> set[str]:
    services = dict.fromkeys(_FIELDS["facilities"][kind]["services"].values())
    if not services:
        raise InvalidOptions(f"CMS publishes no services for {kind}")
    terms = _terms(text)
    if not (found := {s for s in services if all(t.starts(_Name.of(s)) for t in terms)}):
        raise InvalidOptions(f"No service called {text}. Use one of: {'; '.join(services)}")
    return found


def _facility_fits(options: FacilitySearch, services: set[str] | None, place: _Facility) -> bool:
    data = place.data
    chain = _terms(_spelled(options.chain)) if options.chain else []
    names = place.chain | place.names
    size = place.size
    offered = data.get("services")
    return (
        (not options.state or data["state"] == options.state)
        and (not options.city or place.city == _city_key(options.city))
        and (not options.zip or data["zip"] == options.zip)
        and (not options.ccn or data["ccn"] == options.ccn.upper())
        and (not options.hospital_type or data["hospital_type"] == options.hospital_type)
        and (options.min_beds is None or (size is not None and size >= options.min_beds))
        and (options.max_beds is None or (size is not None and size <= options.max_beds))
        and (services is None or (isinstance(offered, list) and not services.isdisjoint(offered)))
        and all(term.starts(names) for term in chain)
    )


def _practice_fits(
    options: PracticeSearch, names: frozenset[str], practice: _Practice, all_states: bool
) -> bool:
    size: _Practice | _Reach = (all_states and practice.reach) or practice
    return (
        (not names or practice.counted(names) >= (options.min_in_specialty or 1))
        and size.clinicians >= (options.min_clinicians or 0)
        and (not options.max_clinicians or size.clinicians <= options.max_clinicians)
        and size.physicians >= (options.min_physicians or 0)
    )


def _with_system(
    fits: list[tuple[int, _Practice]], system: str
) -> tuple[list[tuple[int, _Practice]], int]:
    """The practices with this record system, and how many have no known one."""
    kept, unknown = [], 0
    for pair in fits:
        found = practice_system(pair[1].people)
        unknown += found is None
        if found and system in found.systems:
            kept.append(pair)
    return kept, unknown


def _places(practice: _Practice, locations: _Rows | None) -> list[str]:
    return sorted(
        {
            f"{town}, {state} {code[:5]}"
            for one in practice.enrollments
            for town, state, code in (locations or {}).get(one, ())
        }
    )


_SETTING_NOTE = (
    "main_setting is the place with the largest share of the Medicare visits of clinicians in the "
    "asked specialty, from up to 75 of them. It is mixed when no place reaches min_setting_share "
    "or when most people work elsewhere than the visits say. yearly_checkups_per_office_visit is "
    "near zero in most specialty clinics. A clinician who works for two groups counts in both, so "
    "a small group can look like the other one. visits is not a list of the hospitals where they "
    "work. For that, take the NPIs from practice_clinicians.list and give them to "
    "cms-hospital-affiliations affiliations.search. visits is null where nobody bills enough "
    "visits, as in clinics that bill under their own name."
)


def _where_seen(found: Json | None, released: Json | None) -> Json:
    if released is None or found is None or found["main_setting"] is None:
        return {"main_setting": None, "visits": None}
    visits = {key: value for key, value in found.items() if key != "main_setting"}
    return {
        "main_setting": found["main_setting"],
        "visits": {"year": released["period"], **visits},
    }


def _practice_row(
    practice: _Practice,
    asked: frozenset[str],
    npis: dict[str, list[Row]],
    locations: _Rows | None,
    more_npis: _Rows | None,
    reach: _Reach,
) -> Json:
    enrolled = [row for one in practice.enrollments for row in npis.get(one, [])]
    main = {row["NPI"] for row in enrolled if row["NPI"].strip()}
    others = {row[0] for one in practice.enrollments for row in (more_npis or {}).get(one, ())}
    sites = _places(practice, locations)
    ranked = practice.by_specialty()
    system = practice_system(practice.people)
    doctors = [(name, n) for name, n in ranked if name in _PHYSICIAN_NAMES]
    return {
        "name": practice.name,
        "pac_id": practice.pac_id,
        "state": practice.state,
        "clinicians": practice.clinicians,
        "physicians": practice.physicians,
        "in_asked_specialty": practice.counted(asked) if asked else None,
        "clinicians_all_states": reach.clinicians,
        "physicians_all_states": reach.physicians,
        "states": list(reach.states),
        "main_specialty": _largest(_ranked(practice), asked),
        "main_physician_specialty": _largest(doctors, asked),
        "clinicians_by_specialty": dict(ranked),
        "location_count": None if locations is None else len(sites),
        "locations": None if locations is None else [*sites[:_MAX_LOCATIONS]],
        "group_npis": [*sorted(main)],
        "other_npis": None if more_npis is None else [*sorted(others - main)],
        "has_other_npis": any(row["MULTIPLE_NPI_FLAG"] == "Y" for row in enrolled),
        "record_system": system.data() if system else None,
        "enrollment_ids": list(practice.enrollments),
        "medicare_renewal_due": list(practice.due),
        "url": _GROUPS.record("Group PAC ID", practice.pac_id),
    }


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [CmsQualityAdapter(settings, http)]
